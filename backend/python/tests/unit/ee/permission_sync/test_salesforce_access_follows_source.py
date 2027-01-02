# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Nobody opens in PipesHub what Salesforce does not show them, also while syncs break.

The sync, its access step and the entities processor are real. Salesforce is an in-memory org, and as the real one it
still says Read of a task a restriction rule hides.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce import connector as connector_module
from app.connectors.sources.salesforce.api_errors import SalesforceRequestFailed
from app.ee.permission_sync import salesforce as access_module
from app.models.entities import AppUser, RecordGroup, RecordGroupType
from app.models.permission import EntityType, Permission, PermissionType
from app.services.notification.types import NotificationOutcome
from app.sources.client.salesforce.salesforce import SalesforceResponse
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.trash_store import TrashStore
from tests.unit.connectors.sources.test_connector_workflow_integration import (
    MockTransactionStore,
)
from tests.unit.connectors.sources.test_salesforce_field_security import (
    CASE,
    EVERY_FIELD,
    PRODUCT,
    VALVE,
    _linked,
    _logged_call,
    _OrgWithRights,
    _Set,
)
from tests.unit.connectors.sources.test_salesforce_field_security import (
    _World as _FieldWorld,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    CONNECTOR_ID,
    DEAL,
    NOTES,
    TASK,
    _now,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

ANA, BO, CY, DI = "005000000000001AAA", "005000000000002AAA", "005000000000003AAA", "005000000000004AAA"
ANAS_OTHER_LOGIN = "005000000000009AAA"
NAMES = {ANA: "ana", BO: "bo", CY: "cy", DI: "di"}
EAST, WEST = "00E000000000001EAA", "00E000000000002EAA"
BOS_TASK, NEW_TASK, NEW_DEAL = "00T000000000002EAA", "00T000000000003EAA", "006000000000002AAA"
ACME = "001000000000001AAA"
NO_RIGHT = (400, "INVALID_TYPE")      # without the right to view restriction rules there is no such object
PROFESSIONAL, GROUP, ENTERPRISE = "Professional Edition", "Team Edition", "Enterprise Edition"
DOWN, SPENT, NO_LINE = (503, "SERVER_UNAVAILABLE"), (403, "REQUEST_LIMIT_EXCEEDED"), (None, "")
TOO_SLOW = (400, "QUERY_TIMEOUT")
DAY_MS = 24 * 60 * 60 * 1000
TYPES = {
    "Task": {"Id": "id", "OwnerId": "reference", "Subject": "combobox"},
    "User": {"Id": "id", "UserRoleId": "reference", "IsActive": "boolean", "Department": "string"},
}


def _rule(user: str = f"$User.UserRoleId = '{WEST}'", record: str = "OwnerId = $User.Id", **over: object) -> dict[str, Any]:
    """Who has the role West sees their own tasks alone."""
    return {"Id": "0wZ000000000001AAA", "DeveloperName": "Own_tasks", "IsActive": True, "TargetEntity": "Task",
            "EnforcementType": "Restrict", "UserCriteria": user, "RecordFilter": record, **over}


def _email(person: str) -> str:
    return f"{NAMES.get(person, person)}@example.com"


def _failed(status: int | None, code: str) -> SalesforceResponse:
    return SalesforceResponse(
        success=False, error=f"HTTP {status}", status_code=status, message=json.dumps([{"errorCode": code, "message": "no"}]))


def _each_failed(status: int, code: str) -> SalesforceResponse:
    """The request is answered, and no question in it."""
    return SalesforceResponse(success=True, data={"compositeResponse": [
        {"referenceId": "access_batch_0", "httpStatusCode": status, "body": [{"errorCode": code, "message": "no"}]}]})


class _Org(_OrgWithRights):
    """It also says who may open which record, who is who, and its rules."""

    def __init__(self) -> None:
        super().__init__()
        self.held.clear()
        self.frozen: set[str] = set()
        self.levels: dict[tuple[str, str], str] = {}      # (person, record) -> what Salesforce answers, Read unless given
        self.no_answer: dict[str, tuple[int | None, str]] = {}      # person -> the answer to what they may open
        self.unsaid: dict[str, tuple[int | None, str]] = {}      # words of a query -> the answer to it
        # The next ones, the last for good; None: the rules; a dict: this instead.
        self.rules_answers: list[tuple[int | None, str] | dict[str, Any] | None] = []
        self.edition: str | None = None
        self.composites = 0
        self.checks_left: int | None = None      # then the day's allowance is used up, and nothing is answered
        self.refusals = 0

    def _spent(self) -> bool:
        spent = self.checks_left == 0
        self.refusals += spent
        return spent

    def join(self, *people: str, role: str | None = EAST, sets: Iterable[str] = ("sales",)) -> None:
        for person in people:
            self.add("User", person, Name=person, Email=_email(person), UserType="Standard", UserRoleId=role, IsActive=True)
            self.held[person] = list(sets)

    def closed(self, person: str, *records: str) -> None:
        self.levels.update({(person, record): "None" for record in records})

    def _query(self, q: str, *, deleted: bool) -> SalesforceResponse:
        failed = SPENT if self._spent() else next((answer for words, answer in self.unsaid.items() if words in q), None)
        return _failed(*failed) if failed else super()._query(q, deleted=deleted)

    def _rights(self, sobject: str, where: str) -> list[dict[str, Any]] | None:
        if sobject == "UserRecordAccess":
            person, *records = re.findall(r"'(\w+)'", where)
            gone = {row["Id"] for rows in self.rows.values() for row in rows.values() if row["IsDeleted"]}
            return [{"RecordId": record, "MaxAccessLevel": self.levels.get((person, record), "Read")}
                    for record in records if record not in gone]
        if sobject == "UserLogin":
            return [{"UserId": person} for person in sorted(self.frozen)]
        if sobject == "Organization":
            return [{"OrganizationType": self.edition}]
        if sobject == "PermissionSetAssignment" and ("Product2" in where or "PermissionsViewAllData = true" in where):
            return [{"AssigneeId": person} for person, names in self.held.items() for held in (self.sets[n] for n in names)
                    if ("Product2" in held.reads if "Product2" in where else held.everything)
                    and not (held.for_a_session and "HasActivationRequired = false" in where)
                    and not (held.expired and "ExpirationDate > 2" in where)]
        rows = super()._rights(sobject, where)
        return [self.rows["User"][row["Id"]] for row in rows] if sobject == "User" and rows is not None else rows

    def _only(self, selected: list[str], row: dict[str, Any]) -> dict[str, Any]:
        found = super()._only(selected, row)
        for item in selected:
            of_owner = re.fullmatch(r"TYPEOF Owner WHEN User THEN (\w+) END", item)
            if of_owner:
                del found[item]
                owner = self.rows["User"].get(row["OwnerId"])
                found["Owner"] = owner and {of_owner[1]: owner[of_owner[1]]}
        return found

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        answer = await super().sobject_describe(api_version, sobject)
        if answer.success:
            listed = {field["name"]: field for field in answer.data["fields"]}
            for name, kind in TYPES.get(sobject, {}).items():
                field = listed.setdefault(name, {"name": name, "label": name, "permissionable": False, "custom": False})
                field.update(type=kind, referenceTo=[], calculated=False, encrypted=False)
            answer.data["fields"] = list(listed.values())
        return answer

    async def tooling_query(self, version: str, q: str) -> SalesforceResponse:
        self.asked.append(q)
        if self._spent():
            return _failed(*SPENT)
        answer = self.rules_answers[0] if self.rules_answers else None
        self.rules_answers = self.rules_answers[1:] or self.rules_answers
        if isinstance(answer, dict):
            return SalesforceResponse(success=True, data=answer)
        return await super().tooling_query(version, q) if answer is None else _failed(*answer)

    async def composite(self, version: str, data: dict[str, Any]) -> SalesforceResponse:
        person = re.search(r"UserId='(\w+)'", parse_qs(urlsplit(data["compositeRequest"][0]["url"]).query)["q"][0])
        if person is None:      # what is under a deal
            return await super().composite(version, data)
        self.composites += 1
        await asyncio.sleep(0)      # the other checks under way are sent meanwhile
        if self._spent() or person[1] in self.no_answer:
            return _failed(*self.no_answer.get(person[1], SPENT))
        answer = await super().composite(version, data)
        self.checks_left = self.checks_left and self.checks_left - 1
        return answer

    async def limits(self, version: str) -> SalesforceResponse:
        return SalesforceResponse(success=True, data={})

    def asked_for(self, sobject: str) -> int:
        return sum(f" FROM {sobject}" in q for q in self.asked)


class _World(_FieldWorld):
    """Ana has the role East and Bo the role West. Each has a task on the deal, Ana's with a file, and both open
    everything."""

    def __init__(self, *, synced_before: bool = True) -> None:
        super().__init__()
        rows = self.org.rows
        self.org = _Org()
        self.org.rows = rows
        self.connector.data_source = self.org
        vars(self.connector).pop("_sync_permissions_edges")      # the real one
        self.org.join(ANA)
        self.org.join(BO, role=WEST, sets=("support",))
        self.org.rows["Task"][TASK]["OwnerId"] = ANA
        self.org.add_file(NOTES, "notes.pdf", TASK, "Task")
        open_to_who_opens_the_task = {"SharingPrivacy": "N", "OwnerId": ANA}
        self.org.rows["ContentDocumentLink"][f"{NOTES}-{TASK}"]["ContentDocument"] = open_to_who_opens_the_task
        self.add_task(BOS_TASK, BO)
        self.org.feed[DEAL] = [_logged_call()]
        for person in NAMES:
            self.trash.add_user(_email(person))
        # Whom a sync linked to the connector: the user step links everybody who can sign in.
        self.linked = {ANA, BO} if synced_before else set()
        self.trash.processor.get_all_app_users = self._linked_people
        self.connector._sync_user_list.side_effect = self._link

    async def _link(self, *_: object, **__: object) -> None:
        self.linked = set(self.org.held) - self.org.frozen

    async def _linked_people(self, connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
        return [AppUser(app_name="SALESFORCE", connector_id=CONNECTOR_ID, source_user_id=person, full_name=person,
                        email=_email(person)) for person in sorted(self.linked)]

    def add_task(self, task: str, owner: str, **fields: object) -> None:
        now = {name: _now() for name in ("CreatedDate", "LastModifiedDate", "SystemModstamp")}
        person = self.org.rows["User"][owner]
        self.org.add("Task", task, **{
            "Subject": f"Visit {task}", "Description": "", "Status": "Open", "WhatId": DEAL, "What": {"Type": "Opportunity"},
            "OwnerId": owner, "Owner": person, "CreatedBy": person, **now, **fields})

    def add_deal(self, deal: str) -> None:
        now = {name: _now() for name in ("CreatedDate", "LastModifiedDate", "SystemModstamp")}
        self.org.add("Opportunity", deal, Name="Small deal", StageName="Open", CloseDate="2024-09-01", OwnerId=ANA, **now)

    def _holders(self, item: str) -> set[str]:
        found = set(self.trash.readers(item))
        for above in self.trash.inherits_from(item):
            found |= self._holders(above) if self.trash.row(above) else self.trash.group_readers(above)
        return found

    def opens(self, item: str) -> set[str]:
        """Who opens it, by a grant of their own or through what it takes its access from."""
        return {holder.partition("@")[0] for holder in self._holders(item) if "@" in holder}

    async def broken_sync(self, error: type[Exception] = IncompleteSyncError) -> None:
        with pytest.raises(error):
            await self.connector.run_sync()

    async def full_sync(self) -> None:
        points = self.trash.graph.sync_points
        self.trash.graph.sync_points = {key: point for key, point in points.items() if point.get("keepOnFullSync")}
        await self.connector.run_sync()

    def told(self) -> list[str]:
        """The notices since the last call, each by its title."""
        events = [call.args[0].event for call in self.connector._notify.await_args_list]
        self.messages = self.notices()
        return events

    def card(self) -> dict[str, tuple[str, str]]:
        """What the connector asks its admin to do."""
        return {item.code: (item.severity, item.message) for item in self.connector.last_action_items or ()}


class _Clock:
    def __init__(self) -> None:
        self.ahead = 0

    def __call__(self) -> int:
        return get_epoch_timestamp_in_ms() + self.ahead

    def go(self, days: float) -> None:
        self.ahead += int(days * DAY_MS)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """The clock of the access step."""
    clock = _Clock()
    monkeypatch.setattr(access_module, "get_epoch_timestamp_in_ms", clock, raising=False)
    return clock


def _at_each_check(world: _World, happens: Callable[[], object]) -> None:
    """Call ``happens`` just before Salesforce says what a person may open."""
    answer = world.org.composite

    async def composite(version: str, data: dict[str, Any]) -> SalesforceResponse:
        if "UserRecordAccess" in str(data):
            happens()
        return await answer(version, data)
    world.org.composite = composite


def _crashes_for(world: _World, *people: str) -> None:
    """What they may open cannot be worked out."""
    asks = world.connector._sync_permissions_for_user

    async def crashes(*, user: dict[str, str], **asked: object) -> list[tuple[str, str, str, bool]]:
        if user["Id"] in people:
            raise RuntimeError
        return await asks(user=user, **asked)
    world.connector._sync_permissions_for_user = crashes


def _many(world: _World, count: int = 60) -> list[str]:
    people = [f"0050000000{n:05}AAA" for n in range(100, 100 + count)]
    for person in people:
        world.trash.add_user(_email(person))
    world.org.join(*people)
    return people


async def _stored_edges(store: TrashStore, node: str, collection: str, *, raise_on_error: bool = False) -> list[dict]:
    return store._s.get_edges_from_node(node, collection)


async def _group_holders(store: TrashStore, connector_id: str, groups: list[str]) -> dict[str, list[str]]:
    found = {}
    for key, row in store._s.collections.get("recordGroups", {}).items():
        if row["connectorId"] == connector_id and row["externalGroupId"] in groups:
            edges = store._s.get_edges_to_node(f"recordGroups/{key}", "permission")
            found[row["externalGroupId"]] = [e["_from"].partition("/")[2] for e in edges if e["_from"].startswith("users/")]
    return {group: holders for group, holders in found.items() if holders}


async def _one_link_each(store: TrashStore, org_id: str, connector_id: str, **_: object) -> list[AppUser]:
    """As every store keeps it: one link for a person, to the login that was linked last."""
    return list({user.email: user for user in await MockTransactionStore.get_app_users(store, org_id, connector_id)}.values())


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", _linked, raising=False)
    monkeypatch.setattr(TrashStore, "get_edges_from_node_with_target_name", _stored_edges, raising=False)
    monkeypatch.setattr(TrashStore, "get_record_group_grantees", _group_holders, raising=False)


@pytest.fixture
def world() -> _World:
    return _World()


BOTH, HERS, HIS, NOBODY = {"ana", "bo"}, {"ana"}, {"bo"}, set()
ITEM = "salesforce_restriction_rules"
ROLES, OWNERS, SEE_ALL = "UserRoleId FROM User ", "OwnerId FROM Task ", "PermissionsViewAllData = true"      # what a rule compares


class TestARestrictionRule:
    async def test_hides_the_tasks_with_their_files_and_their_text_from_whom_it_concerns(self, world: _World) -> None:
        world.org.rules = [_rule()]
        await world.sync()

        assert (world.opens(TASK), world.opens(world.task_file), world.opens(BOS_TASK)) == (HERS, HERS, BOTH)
        assert world.opens(DEAL) == world.opens(CASE) == BOTH
        text = await world.text(DEAL)
        assert "Call Bo" not in text
        assert "cross" not in text
        assert "restriction rule" in world.notices()

    async def test_that_is_switched_on_changed_and_switched_off_is_followed_by_the_next_sync(
        self, world: _World, clock: _Clock,
    ) -> None:
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)

        world.org.rules = [_rule()]
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert "Call Bo" not in await world.text(DEAL)

        world.org.rules = [_rule(f"$User.UserRoleId = '{EAST}'")]
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, HIS)

        world.org.rules = []
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)

    async def test_switched_on_and_off_again_does_not_read_all_deals_each_time(self, world: _World, clock: _Clock) -> None:
        """Their text comes back once no rule was there for a day."""
        await world.sync()
        world.org.rules = [_rule()]
        await world.sync()
        world.trash.settle()

        for rules in ([], [_rule()], []):
            world.org.rules = rules
            await world.sync()
            clock.go(0.5)
            await world.sync()
        assert DEAL not in world.trash.written
        assert CASE not in world.trash.written

        clock.go(0.6)
        await world.sync()
        assert world.read_again(DEAL)
        assert "Call Bo" in await world.text(DEAL)

    @pytest.mark.parametrize("over", [{"IsActive": False}, {"EnforcementType": "Scoping"}, {"TargetEntity": "Event"}])
    async def test_that_hides_no_task_changes_nothing(self, world: _World, over: dict[str, object]) -> None:
        world.org.rules = [_rule(**over)]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)
        assert world.notices() == ""

    async def test_nobody_can_work_out_closes_tasks_to_whom_it_may_concern_and_the_admin_is_told(self, world: _World) -> None:
        world.org.rules = [_rule(record="Subject LIKE 'Call%'")]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, HERS)
        assert "Own_tasks" in world.notices()

    async def test_of_which_nobody_can_say_whom_it_concerns_leaves_each_their_own(self, world: _World) -> None:
        world.org.rules = [_rule(f"$User.UserRoleId = '{WEST}' || $User.Department = 'Sales'")]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, HIS)
        assert "Own_tasks" in world.notices()

    async def test_by_a_custom_permission_is_followed(self, world: _World) -> None:
        asked = world.org._rights
        its_set = "0PS000000000001AAA"
        setup = {"CustomPermission": [{"Id": "0CP000000000001AAA"}], "SetupEntityAccess": [{"ParentId": its_set}]}

        def _rights(sobject: str, where: str) -> list[dict[str, Any]] | None:
            if f"PermissionSetId IN ('{its_set}')" in where and sobject == "PermissionSetAssignment":
                return [{"AssigneeId": BO, "PermissionSet": {"HasActivationRequired": False}}]
            return setup[sobject] if sobject in setup else asked(sobject, where)
        world.org._rights = _rights
        world.org.rules = [_rule("$Permission.Sees_own_tasks = true")]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert "cannot work out" not in world.notices()

    async def test_does_not_bind_who_sees_all_data(self, world: _World) -> None:
        world.org.sets["support"].everything = True
        world.org.rules = [_rule()]
        await world.sync()

        assert world.opens(TASK) == BOTH

    async def test_by_the_role_of_the_owner_is_followed(self, world: _World) -> None:
        world.org.rules = [_rule("$User.IsActive = true", "Owner:User.UserRoleId = $User.UserRoleId")]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, HIS)

    async def test_by_role_shows_who_has_none_the_tasks_of_others_without_one(self, world: _World) -> None:
        world.org.join(CY, DI, role=None)
        world.add_task(NEW_TASK, DI)
        world.org.rules = [_rule("$User.IsActive = true", "Owner:User.UserRoleId = $User.UserRoleId")]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(NEW_TASK)) == (HERS, HIS, {"cy", "di"})
        assert "cannot work out" not in world.notices()

    async def test_binds_whom_the_connected_user_does_not_see_and_the_admin_is_told(self, world: _World) -> None:
        answers = world.org.soql_query

        async def soql_query(api_version: str, q: str) -> SalesforceResponse:
            answer = await answers(api_version, q)
            if "UserRoleId FROM User" in q:
                answer.data["records"] = [row for row in answer.data["records"] if row["Id"] != ANA]
            return answer
        world.org.soql_query = soql_query
        world.org.rules = [_rule()]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, HIS)
        assert "did not show the connected user every person" in world.notices()

    async def test_leaves_whom_it_did_a_task_that_was_archived(self, world: _World) -> None:
        """Salesforce archives a task after a year. Then only queryAll returns it."""
        answers = world.org.soql_query

        async def soql_query(api_version: str, q: str) -> SalesforceResponse:
            answer = await answers(api_version, q)
            answer.data["records"] = [row for row in answer.data["records"] if row.get("Id") != BOS_TASK]
            return answer
        await world.sync()
        world.org.soql_query = soql_query
        world.org.rules = [_rule()]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert "every person" not in world.notices()

    async def test_asks_the_admin_for_nothing_where_a_task_was_deleted_for_good(self, world: _World) -> None:
        """The sync did not hear of it, and no query returns it."""
        await world.sync()
        del world.org.rows["Task"][BOS_TASK]
        world.org.rules = [_rule("$User.IsActive = true")]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, NOBODY)
        assert "Give the connected user" not in world.notices()

    async def test_hides_what_is_kept_for_a_person_salesforce_gave_no_answer_about(self, world: _World) -> None:
        await world.sync()
        world.org.rules, world.org.no_answer = [_rule()], {BO: DOWN}
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(DEAL)) == (HERS, BOTH, BOTH)

    async def test_is_judged_by_the_owner_a_task_has_once_everybody_was_asked_about(self, world: _World) -> None:
        """The checks of each person can take hours."""
        world.org.rules = [_rule()]
        handed_over = world.org.composite

        async def composite(version: str, data: dict[str, Any]) -> SalesforceResponse:
            world.org.rows["Task"][BOS_TASK]["OwnerId"] = ANA
            return await handed_over(version, data)
        world.org.composite = composite
        await world.sync()

        assert world.opens(BOS_TASK) == HERS


class TestWithoutTheRightToReadTheRules:
    """The connected user may not view restriction rules: then Salesforce says there is no such object."""

    async def test_a_connector_from_before_works_as_it_did(self, world: _World) -> None:
        world.org.rules_answers = [NO_RIGHT]
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)
        world.trash.settle()

        world.add_task(NEW_TASK, ANA)
        await world.sync()
        assert world.opens(NEW_TASK) == BOTH, "a new task"

        world.org.closed(BO, TASK)
        await world.sync()
        assert world.opens(TASK) == HERS
        world.org.levels.clear()
        await world.sync()
        assert world.opens(TASK) == BOTH, "access lost for one sync"

        world.org.join(CY)
        world.org.closed(ANA, TASK)
        await world.sync()
        assert world.opens(TASK) == {"bo", "cy"}, "a task that goes from Ana to a new colleague"

        world.org.sets["admin"] = _Set(everything=True)
        world.org.join(DI, sets=("admin",))
        await world.sync()
        assert world.opens(BOS_TASK) == {"ana", "bo", "cy", "di"}, "somebody new who sees all data"

        world.delete(NEW_TASK)
        await world.sync()
        world.restore(NEW_TASK)
        await world.sync()
        assert world.opens(NEW_TASK) == {"ana", "bo", "cy", "di"}, "a restored task"

        assert DEAL not in world.trash.written, "no text is written again"
        assert world.connector.kept_unread_access is False, "a licence key opens the connector all the same"

    async def test_from_day_one_the_admin_reads_what_will_happen_and_when(
        self, world: _World, clock: _Clock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(clock, "ahead", 1_900_000_000_000 - get_epoch_timestamp_in_ms())      # 17 March 2030
        world.org.rules_answers = [NO_RIGHT]
        await world.sync()

        assert world.told() == ["cannot read the restriction rules"]
        assert "From 31 March 2030 on, only people with the View All Data permission see tasks" in world.messages
        assert "the View Setup and Configuration and View Restriction and Scoping Rules permissions" in world.messages
        assert world.card() == {ITEM: ("warning", world.messages)}

        await world.sync()
        clock.go(0.9)
        await world.sync()
        assert world.told() == [], "once a day"
        assert ITEM in world.card()

        clock.go(0.2)
        await world.sync()
        assert world.told() == ["cannot read the restriction rules"]
        assert "From 31 March 2030 on" in world.messages

    async def test_after_14_days_tasks_are_closed_and_the_right_opens_them_again(self, world: _World, clock: _Clock) -> None:
        """Bo's rule is there all the time, and nobody can know it."""
        world.org.sets["admin"] = _Set(everything=True)
        world.org.join(DI, sets=("admin",))
        world.org.rules, world.org.rules_answers = [_rule()], [NO_RIGHT]
        await world.sync()
        clock.go(13.9)
        await world.sync()
        assert world.opens(TASK) == world.opens(world.task_file) == {"ana", "bo", "di"}
        world.told()

        clock.go(0.2)
        await world.sync()
        assert world.opens(TASK) == world.opens(world.task_file) == world.opens(BOS_TASK) == {"di"}
        assert world.opens(DEAL) == {"ana", "bo", "di"}
        assert "Call Bo" not in await world.text(DEAL)
        assert "cannot read the restriction rules" in world.told(), "though it was told today"
        assert world.card()[ITEM][0] == "error"
        assert "So only people with the View All Data permission see tasks" in world.card()[ITEM][1]

        world.org.rules_answers = []
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == ({"ana", "di"}, {"ana", "bo", "di"})
        assert world.card() == {}
        world.told()

        world.org.rules = []
        await world.sync()
        clock.go(1.1)
        await world.sync()
        assert world.opens(TASK) == {"ana", "bo", "di"}
        assert "Call Bo" in await world.text(DEAL)
        assert "cannot read the restriction rules" not in world.told()

    async def test_the_last_list_counts_from_when_it_was_read(self, world: _World, clock: _Clock) -> None:
        world.org.rules = [_rule()]
        await world.sync()
        world.trash.settle()
        clock.go(30)
        await world.sync()

        world.org.rules_answers = [NO_RIGHT]
        world.add_task(NEW_TASK, ANA)
        clock.go(13)
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(NEW_TASK)) == (HERS, BOTH, HERS)
        assert DEAL not in world.trash.written

        clock.go(2)
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(NEW_TASK)) == (NOBODY, NOBODY, NOBODY)
        assert DEAL not in world.trash.written, "their text said nothing of tasks before"

    async def test_a_new_connector_shows_tasks_once_it_has_read_them(self) -> None:
        world = _World(synced_before=False)
        world.org.rules_answers = [NO_RIGHT]
        for _ in range(2):
            await world.sync()
            assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(DEAL)) == (NOBODY, NOBODY, BOTH)
            assert "Call Bo" not in await world.text(DEAL)
        assert world.told() == ["cannot read the restriction rules"]
        assert world.card() == {ITEM: ("error", world.messages)}

        world.org.rules_answers = []
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)
        assert world.card() == {}

    async def test_a_new_connector_with_the_right_is_open_from_the_first_sync(self) -> None:
        world = _World(synced_before=False)
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)
        assert (world.told(), world.card()) == ([], {})

    async def test_with_no_days_to_wait_tasks_are_closed_at_once(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(access_module, "TASK_RULES_COUNT_FOR_DAYS", 0)
        world.org.rules_answers = [NO_RIGHT]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(DEAL)) == (NOBODY, NOBODY, BOTH)
        assert "Call Bo" not in await world.text(DEAL)
        assert world.card()[ITEM][0] == "error"

        world.org.rules_answers = []
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)

    @pytest.mark.parametrize("days", [0, 14])
    async def test_rules_read_earlier_in_the_sync_count_to_its_end(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, days: int,
    ) -> None:
        monkeypatch.setattr(access_module, "TASK_RULES_COUNT_FOR_DAYS", days)
        world.org.rules, world.org.rules_answers = [_rule()], [None, DOWN]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)

    async def test_a_full_sync_goes_by_them_too(self, world: _World, clock: _Clock) -> None:
        world.org.rules = [_rule()]
        await world.sync()
        world.org.rules_answers = [NO_RIGHT]
        clock.go(1)
        await world.full_sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)

        from_before = _World()
        from_before.org.rules_answers = [NO_RIGHT]
        await from_before.full_sync()
        assert from_before.opens(TASK) == BOTH, "the first sync after the update"
        clock.go(14)
        await from_before.full_sync()
        assert from_before.opens(TASK) == NOBODY, "its days go on"

    async def test_so_does_a_full_sync_after_one_that_stopped_at_once(self, world: _World) -> None:
        """The first sync after the update cannot even begin, and its access step reads the rules."""
        await world.sync()
        points = world.trash.graph.sync_points
        for key in [key for key in points if "task_rules" in key]:
            del points[key]
        world.org.rules = [_rule()]
        world.connector._reinitialize_token_if_needed.side_effect = RuntimeError
        await world.broken_sync(RuntimeError)
        assert world.opens(TASK) == HERS

        world.connector._reinitialize_token_if_needed.side_effect = None
        world.org.rules_answers = [NO_RIGHT]
        await world.full_sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)

    async def test_no_rules_prove_nothing_where_the_field_rights_cannot_be_read_either(self) -> None:
        world = _World(synced_before=False)
        world.org.refused["FieldPermissions"] = (400, "INVALID_TYPE")
        await world.sync()

        assert (world.opens(TASK), world.opens(DEAL)) == (NOBODY, BOTH)
        assert ITEM in world.card()

        world.connector._sync_accounts.side_effect = SalesforceRequestFailed(None, None)
        await world.broken_sync(SalesforceRequestFailed)      # before it came to the field rights
        world.connector._sync_accounts.side_effect = None
        await world.sync()
        assert world.opens(TASK) == NOBODY

    async def test_a_connector_that_is_signed_in_to_another_org_is_new(self, world: _World, clock: _Clock) -> None:
        def signed_in(org: str) -> None:
            world.config["credentials"] = {"id": f"https://login.salesforce.com/id/{org}/{ANA}"}
        await world.sync()      # with a token from before, that names no org
        world.org.rules_answers = [NO_RIGHT]
        for org in ("00D000000000001EAA", "00D000000000001"):      # the same one, in both its spellings
            signed_in(org)
            clock.go(1)
            await world.sync()
            assert world.opens(TASK) == BOTH
            assert world.card()[ITEM][0] == "warning"

        signed_in("00D000000000002EAA")
        await world.sync()
        assert (world.opens(TASK), world.opens(DEAL)) == (NOBODY, BOTH)
        assert world.card()[ITEM][0] == "error"

    async def test_settings_that_cannot_be_read_do_not_say_that_it_is_the_same_org(self, world: _World) -> None:
        """Their store answers a failure like a key that nobody set, unless it is asked to raise it."""
        world.config["credentials"] = {"id": f"https://login.salesforce.com/id/00D000000000001EAA/{ANA}"}
        await world.sync()
        world.config["credentials"] = {"id": f"https://login.salesforce.com/id/00D000000000002EAA/{ANA}"}
        world.org.rules_answers = [NO_RIGHT]
        world.add_task(NEW_TASK, ANA)
        settings, answers = world.connector.config_service, world.connector.config_service.get_config

        async def fails(_key: str, default: object = None, *, raise_on_error: bool = False, **_: object) -> object:
            if raise_on_error:
                raise ConnectionError
            return default

        async def then_they_fail() -> str:      # the sync has read its filters
            settings.get_config = fails
            return "59.0"

        world.connector._get_api_version.side_effect = then_they_fail
        await world.broken_sync(ConnectionError)
        assert world.trash.row(NEW_TASK) is None

        world.connector._get_api_version.side_effect, settings.get_config = None, answers
        await world.sync()
        assert (world.opens(TASK), world.opens(NEW_TASK), world.opens(DEAL)) == (NOBODY, NOBODY, BOTH)

    async def test_nor_does_the_edition_of_one_org_count_for_another(self, world: _World) -> None:
        world.config["credentials"] = {"id": f"https://login.salesforce.com/id/00D000000000001EAA/{ANA}"}
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        await world.sync()
        assert world.opens(TASK) == BOTH

        world.config["credentials"] = {"id": f"https://login.salesforce.com/id/00D000000000002EAA/{ANA}"}
        world.org.edition = ENTERPRISE
        await world.sync()
        assert world.opens(TASK) == NOBODY

    async def test_a_connector_that_gets_its_licence_later_is_new(self) -> None:
        """Without one nobody but its creator read it."""
        world = _World(synced_before=False)
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        world.connector._sync_user_list.side_effect = None      # links nobody
        world.org.rules_answers = [NO_RIGHT]
        await world.sync()
        assert world.org.asked_for("RestrictionRule") == 0
        assert not [key for key in world.trash.graph.sync_points if "task_rules" in key]
        assert (world.told(), world.card()) == ([], {})

        world.trash.processor.skips_permission_writes = AsyncMock(return_value=False)
        world.connector._sync_user_list.side_effect = world._link
        await world.sync()
        assert (world.opens(TASK), world.opens(DEAL)) == (NOBODY, BOTH)


class TestWhileSalesforceDoesNotAnswerAboutTheRules:
    @pytest.mark.parametrize("answer", [{"records": [], "done": False}, {"records": []}, {}], ids=["more follow", "or not said", "no list"])
    async def test_a_list_that_need_not_be_whole_is_no_answer(self, world: _World, answer: dict[str, Any]) -> None:
        world.org.rules = [_rule()]
        await world.sync()
        world.org.rules_answers = [answer]
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert ITEM in world.card()

    async def test_the_last_ones_count_and_no_step_fails(self, world: _World) -> None:
        world.org.rules = [_rule()]
        await world.sync()
        world.trash.settle()
        world.told()

        world.org.rules_answers = [DOWN]
        world.add_task(NEW_TASK, ANA)
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(NEW_TASK)) == (HERS, BOTH, HERS)
        assert DEAL not in world.trash.written
        assert world.told() == ["sync finished with problems"]
        assert "is not followed" in world.messages
        assert world.card() == {}, "an answer that may pass is nothing to do for the admin"

    async def test_that_lasts_the_admin_reads_when_tasks_are_closed(self, world: _World, clock: _Clock) -> None:
        world.org.rules_answers = [DOWN]
        await world.sync()
        assert world.card() == {}

        clock.go(1)
        await world.sync()
        assert world.card()[ITEM][0] == "warning"
        assert world.opens(TASK) == BOTH

        clock.go(14)
        await world.broken_sync()
        assert world.opens(TASK) == NOBODY
        assert world.card()[ITEM][0] == "error"

    async def test_a_new_connector_reads_its_deals_later_rather_than_twice(self) -> None:
        world = _World(synced_before=False)
        world.org.rules_answers = [DOWN]
        await world.broken_sync()
        assert world.trash.row(DEAL) is None

        world.org.rules_answers = []
        await world.sync()
        assert (world.opens(TASK), world.opens(DEAL)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)

    async def test_or_about_what_they_compare_nobody_gains_a_task_this_once(self, world: _World) -> None:
        world.org.rules = [_rule()]
        await world.sync()
        world.told()

        world.add_task(NEW_TASK, BO)
        world.org.join(CY)
        world.org.closed(ANA, BOS_TASK)
        values = world.org.soql_query

        async def soql_query(api_version: str, q: str) -> SalesforceResponse:
            return _failed(*DOWN) if "UserRoleId FROM User" in q else await values(api_version, q)
        world.org.soql_query = soql_query
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(NEW_TASK)) == (HERS, HIS, NOBODY)
        assert world.opens(DEAL) == {"ana", "bo", "cy"}, "of all else the answers count"
        assert world.connector.kept_unread_access is True
        assert "could not be read" in world.notices()

        world.org.soql_query = values
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(NEW_TASK)) == (
            {"ana", "cy"}, {"bo", "cy"}, {"ana", "bo", "cy"})
        assert world.connector.kept_unread_access is False


class TestWhileSalesforceDoesNotSayWhatTheRulesCompare:
    """Such as who owns which task. A rule for Bo is switched on while he opens Ana's task."""

    @pytest.mark.parametrize("compared", [ROLES, OWNERS])
    async def test_after_the_checks_of_each_person_it_goes_by_what_it_was_told_before_them(
        self, world: _World, compared: str,
    ) -> None:
        await world.sync()
        world.org.rules = [_rule()]
        _at_each_check(world, lambda: world.org.unsaid.update({compared: DOWN}))
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert world.connector.kept_unread_access is False

    async def test_as_the_checks_used_up_the_allowance_it_does_so_too(self, world: _World) -> None:
        await world.sync()
        world.org.rules, world.org.checks_left = [_rule()], len(BOTH)
        await world.broken_sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)

    async def test_before_them_it_goes_by_what_it_is_told_then(self, world: _World) -> None:
        await world.sync()
        world.org.rules, world.org.unsaid = [_rule()], {ROLES: DOWN}
        _at_each_check(world, lambda: world.org.unsaid.clear())
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert "could not be read" not in world.notices()

    async def test_of_a_rule_that_changed_meanwhile_what_it_was_told_before_does_not_count(self, world: _World) -> None:
        await world.sync()
        world.org.rules = [_rule()]

        def changed() -> None:
            world.org.rules, world.org.unsaid = [_rule(f"$User.UserRoleId = '{EAST}'")], {ROLES: DOWN}
        _at_each_check(world, changed)
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH), "as it was"
        assert world.connector.kept_unread_access is True

    @pytest.mark.parametrize("compared", [ROLES, OWNERS, SEE_ALL])
    async def test_each_time_tasks_close_after_14_days_to_all_but_who_sees_all_data(
        self, world: _World, clock: _Clock, monkeypatch: pytest.MonkeyPatch, compared: str,
    ) -> None:
        monkeypatch.setattr(clock, "ahead", 1_900_000_000_000 - get_epoch_timestamp_in_ms())      # 17 March 2030
        world.org.sets["admin"] = _Set(everything=True)
        world.org.join(DI, sets=("admin",))
        await world.sync()
        world.told()

        world.org.rules, world.org.unsaid = [_rule()], {compared: DOWN}
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == ({"ana", "bo", "di"},) * 2
        assert world.told() == ["sync finished with problems"], "an answer that may pass is no news until it lasts"

        clock.go(1)
        await world.sync()
        assert "cannot follow the restriction rules" in world.told()
        assert "If it lasts until 31 March 2030, only people with the View All Data permission see tasks" in world.messages
        clock.go(12.9)
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == ({"ana", "bo", "di"},) * 2
        world.told()

        clock.go(0.2)
        await world.sync()
        left = NOBODY if compared == SEE_ALL else {"di"}
        assert world.opens(TASK) == world.opens(world.task_file) == world.opens(BOS_TASK) == left
        assert world.opens(DEAL) == {"ana", "bo", "di"}
        assert "cannot follow the restriction rules" in world.told(), "though it was told today"
        assert "So only people with the View All Data permission see tasks" in world.messages
        assert "Scoping" not in world.messages
        assert world.card() == {}, "no right is missing"

        world.org.unsaid = {}
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == ({"ana", "di"}, {"ana", "bo", "di"})
        assert world.told() == []
        clock.go(13)
        world.org.unsaid = {compared: DOWN}
        await world.sync()
        assert world.opens(BOS_TASK) == {"ana", "bo", "di"}, "the days begin again with each answer"

    async def test_after_days_without_the_rules_tasks_stay_open_for_what_is_left_of_the_14(
        self, world: _World, clock: _Clock,
    ) -> None:
        await world.sync()
        world.org.rules, world.org.rules_answers = [_rule()], [DOWN]
        clock.go(10)
        await world.sync()
        world.org.rules_answers, world.org.unsaid = [], {ROLES: DOWN}
        clock.go(3.9)
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)

        clock.go(0.2)
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (NOBODY, NOBODY)

    async def test_nor_which_rules_there_are_the_admin_hears_of_the_rules(self, world: _World, clock: _Clock) -> None:
        world.org.rules = [_rule()]
        await world.sync()
        world.told()
        world.org.rules_answers, world.org.unsaid = [DOWN], {ROLES: DOWN}
        clock.go(1)
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert world.told() == ["cannot read the restriction rules", "sync finished with problems"]
        assert ITEM in world.card()

    async def test_with_no_days_to_wait_tasks_are_closed_at_once(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(access_module, "TASK_RULES_COUNT_FOR_DAYS", 0)
        await world.sync()
        world.org.rules, world.org.unsaid = [_rule()], {OWNERS: DOWN}
        await world.sync()

        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(DEAL)) == (NOBODY, NOBODY, BOTH)
        assert "So only people with the View All Data permission see tasks" in world.notices()

    async def test_a_new_connector_shows_tasks_once_it_was_told(self) -> None:
        world = _World(synced_before=False)
        world.org.rules, world.org.unsaid = [_rule()], {ROLES: DOWN}
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK), world.opens(DEAL)) == (NOBODY, NOBODY, BOTH)

        world.org.unsaid = {}
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)


class TestAnEditionWithoutRestrictionRules:
    """It has no such object either, so Salesforce is taken to answer as it does to a user without the right to read them."""

    @pytest.mark.parametrize("synced_before", [True, False])
    @pytest.mark.parametrize(("edition", "answer"), [
        (PROFESSIONAL, NO_RIGHT), (GROUP, NO_RIGHT), ("Personal Edition", NO_RIGHT), ("Contact Manager Edition", NO_RIGHT),
        ("Base Edition", NO_RIGHT), (PROFESSIONAL, (403, "INSUFFICIENT_ACCESS")), (PROFESSIONAL, (404, "NOT_FOUND")),
    ])
    async def test_shows_tasks_for_good_and_asks_the_admin_for_nothing(
        self, clock: _Clock, edition: str, answer: tuple[int, str], *, synced_before: bool,
    ) -> None:
        world = _World(synced_before=synced_before)
        world.org.edition, world.org.rules_answers = edition, [answer]
        assert await world.connector.test_connection_and_access() is True
        assert world.card() == {}

        for days in (0, 0.5, 13, 30):
            clock.go(days)
            await world.sync()
            assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
            assert "Call Bo" in await world.text(DEAL)
            assert (world.told(), world.card()) == ([], {})

    async def test_needs_no_proof_from_the_field_rights(self, clock: _Clock) -> None:
        world = _World(synced_before=False)
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        world.org.refused["FieldPermissions"] = (400, "INVALID_TYPE")
        await world.sync()
        assert world.opens(TASK) == BOTH
        assert world.card() == {}

        clock.go(30)
        world.connector._sync_accounts.side_effect = SalesforceRequestFailed(None, None)
        await world.broken_sync(SalesforceRequestFailed)      # before it came to the field rights
        assert world.opens(TASK) == BOTH
        assert world.card() == {}

    @pytest.mark.parametrize("edition", [PROFESSIONAL, ENTERPRISE])
    async def test_is_asked_about_once_a_day(self, world: _World, clock: _Clock, edition: str) -> None:
        world.org.edition, world.org.rules_answers = edition, [NO_RIGHT]
        await world.sync()
        await world.full_sync()
        clock.go(0.9)
        await world.connector.test_connection_and_access()
        assert world.org.asked_for("Organization") == 1

        clock.go(0.1)
        await world.sync()
        assert world.org.asked_for("Organization") == 2

    @pytest.mark.parametrize("answer", [None, DOWN])
    async def test_is_not_asked_about_unless_the_rules_are_refused_for_good(
        self, world: _World, clock: _Clock, answer: tuple[int, str] | None,
    ) -> None:
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [answer]
        await world.sync()
        clock.go(1)
        await world.sync()

        assert world.org.asked_for("Organization") == 0
        assert (ITEM in world.card()) is (answer is not None)

    async def test_opens_tasks_once_the_connected_user_may_see_which_it_is(self, world: _World, clock: _Clock) -> None:
        """There the one right is all that is missing, and what the card says of it holds at once."""
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        world.org.refused["Organization"] = NO_RIGHT
        await world.sync()
        clock.go(14)
        await world.sync()
        assert world.opens(TASK) == NOBODY
        assert "on Professional and Group Edition the first is enough" in world.card()[ITEM][1]

        world.org.refused.clear()
        assert await world.connector.test_connection_and_access() is True
        assert world.card() == {}
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
        assert "Call Bo" in await world.text(DEAL)

    @pytest.mark.parametrize("edition", [
        ENTERPRISE, "Performance Edition", "Unlimited Edition", "Developer Edition", "Another Edition", "Professional",
        "professional edition", "Professional Edition Plus", None, (400, "INVALID_FIELD"), (403, "INSUFFICIENT_ACCESS"), "cut",
    ])
    async def test_is_no_other_and_none_salesforce_does_not_name(
        self, world: _World, clock: _Clock, edition: str | tuple[int, str] | None,
    ) -> None:
        def says(org: _Org) -> None:
            org.rules_answers = [NO_RIGHT]
            if edition == "cut":
                org.edition, org.cut_short = PROFESSIONAL, "SELECT OrganizationType"
            elif isinstance(edition, tuple):
                org.refused["Organization"] = edition
            else:
                org.edition = edition

        says(world.org)
        await world.sync()
        assert world.opens(TASK) == BOTH
        assert world.told() == ["cannot read the restriction rules"]
        assert world.card() == {ITEM: ("warning", world.messages)}
        clock.go(14)
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (NOBODY, NOBODY)
        assert "Call Bo" not in await world.text(DEAL)
        assert world.card()[ITEM][0] == "error"

        new = _World(synced_before=False)
        says(new.org)
        await new.sync()
        assert (new.opens(TASK), new.opens(DEAL)) == (NOBODY, BOTH)
        assert new.card()[ITEM][0] == "error"

    @pytest.mark.parametrize(("answer", "error"), [(DOWN, IncompleteSyncError), (NO_LINE, RuntimeError)])
    async def test_that_gets_no_answer_now_is_as_if_the_rules_got_none(
        self, world: _World, clock: _Clock, answer: tuple[int | None, str], error: type[Exception],
    ) -> None:
        world.org.rules_answers, world.org.refused["Organization"] = [NO_RIGHT], answer
        await world.sync()
        assert world.opens(TASK) == BOTH
        assert world.told() == ["sync finished with problems"]
        assert world.card() == {}
        clock.go(14)
        await world.broken_sync(error)
        assert world.opens(TASK) == NOBODY

        new = _World(synced_before=False)
        new.org.rules_answers, new.org.refused["Organization"] = [NO_RIGHT], answer
        await new.broken_sync(error)
        assert new.trash.row(DEAL) is None, "read later rather than twice"
        new.org.refused.clear()
        new.org.edition = PROFESSIONAL
        await new.sync()
        assert (new.opens(TASK), new.opens(DEAL)) == (BOTH, BOTH)
        assert "Call Bo" in await new.text(DEAL)

    async def test_that_the_store_cannot_keep_stops_the_sync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """It is not that Salesforce refused the deals, as it did the rules just before."""
        world = _World(synced_before=False)
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        points = world.connector.records_sync_point
        keep = points.update_sync_point

        async def update_sync_point(key: str, data: dict[str, Any], *args: object, **kwargs: object) -> dict[str, Any]:
            if data.get("edition"):
                raise ConnectionError
            return await keep(key, data, *args, **kwargs)
        monkeypatch.setattr(points, "update_sync_point", update_sync_point)

        await world.broken_sync(ConnectionError)

    @pytest.mark.parametrize("edition", [ENTERPRISE, None])
    async def test_that_the_org_has_left_gives_it_no_new_days(self, world: _World, clock: _Clock, edition: str | None) -> None:
        """Tasks stay open for 14 days after Salesforce last named it: another name says nothing of the org's rules."""
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        await world.sync()

        world.org.edition = edition
        for days in (1, 12.9):
            clock.go(days)
            await world.sync()
            assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
            assert world.card()[ITEM][0] == "warning"
        clock.go(0.2)
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (NOBODY, NOBODY)
        assert world.card()[ITEM][0] == "error"

    async def test_that_the_org_left_while_the_connector_was_off_opens_nothing(self, world: _World, clock: _Clock) -> None:
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        await world.sync()
        assert world.opens(TASK) == BOTH

        clock.go(200)
        world.org.edition, world.org.rules = ENTERPRISE, [_rule()]
        world.add_task(NEW_TASK, ANA)
        await world.sync()
        assert (world.opens(TASK), world.opens(NEW_TASK), world.opens(DEAL)) == (NOBODY, NOBODY, BOTH)
        assert world.card()[ITEM][0] == "error"

    async def test_that_the_org_has_left_before_its_first_sync_gives_it_none(self, clock: _Clock) -> None:
        """Nobody has seen a task yet."""
        world = _World(synced_before=False)
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        await world.connector.test_connection_and_access()

        clock.go(1)
        world.org.edition = ENTERPRISE
        await world.sync()
        assert (world.opens(TASK), world.opens(DEAL)) == (NOBODY, BOTH)
        assert world.card()[ITEM][0] == "error"

    async def test_is_forgotten_once_salesforce_gives_rules(self, world: _World) -> None:
        """The org has left it, and the connected user got the right and lost it again, all on one day."""
        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        await world.sync()
        assert world.opens(TASK) == BOTH

        world.org.edition, world.org.rules, world.org.rules_answers = ENTERPRISE, [_rule()], []
        await world.sync()
        assert world.opens(TASK) == HERS
        world.org.rules_answers = [NO_RIGHT]
        await world.sync()
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)
        assert world.card()[ITEM][0] == "warning"

    async def test_ends_the_rules_of_an_org_that_moves_there(self, world: _World, clock: _Clock) -> None:
        world.org.edition, world.org.rules = ENTERPRISE, [_rule()]
        await world.sync()
        assert world.opens(TASK) == HERS

        world.org.edition, world.org.rules_answers = PROFESSIONAL, [NO_RIGHT]
        await world.sync()
        assert world.opens(TASK) == BOTH
        assert world.card() == {}
        clock.go(1)
        await world.sync()
        assert "Call Bo" in await world.text(DEAL)


class TestTheConnectionTest:
    async def test_names_the_missing_right_before_the_first_sync(self) -> None:
        world = _World(synced_before=False)
        world.org.rules_answers = [NO_RIGHT]

        assert await world.connector.test_connection_and_access() is True
        severity, message = world.card()[ITEM]
        assert severity == "error"
        assert "View Restriction and Scoping Rules" in message
        assert world.told() == [], "each process runs it when it first needs the connector, also to open a file"

        world.org.rules_answers = []
        assert await world.connector.test_connection_and_access() is True
        assert world.card() == {}

    async def test_gives_a_connector_from_before_its_days(self, world: _World) -> None:
        world.org.rules_answers = [NO_RIGHT]
        assert await world.connector.test_connection_and_access() is True
        assert world.card()[ITEM][0] == "warning"

        await world.sync()
        assert world.opens(TASK) == BOTH

    async def test_goes_by_what_it_is_told_now(self, world: _World) -> None:
        """The last sync could read neither the rules nor the field rights. Since then an admin gave both rights."""
        world.org.rules_answers, world.org.refused["FieldPermissions"] = [NO_RIGHT], NO_RIGHT
        await world.sync()
        assert ITEM in world.card()

        world.org.rules_answers = []
        world.org.refused.clear()
        assert await world.connector.test_connection_and_access() is True
        assert world.card() == {}

    @pytest.mark.parametrize("answer", [DOWN, NO_LINE])
    async def test_passes_where_the_question_gets_no_answer(self, answer: tuple[int | None, str]) -> None:
        world = _World(synced_before=False)
        world.org.rules_answers = [answer]

        assert await world.connector.test_connection_and_access() is True
        assert world.card() == {}

    async def test_asks_nothing_without_a_licence(self, world: _World) -> None:
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        world.org.rules_answers = [NO_RIGHT]

        assert await world.connector.test_connection_and_access() is True
        assert (world.org.asked, world.card(), world.trash.graph.sync_points) == ([], {}, {})


def _readers_all_the_while(world: _World, item: str) -> set[frozenset[str]]:
    """Who can open the item from now on: at each check of a person, and once a group is written."""
    seen: set[frozenset[str]] = set()
    _at_each_check(world, lambda: seen.add(frozenset(world.opens(item))))
    write = world.trash.processor.on_new_record_groups

    async def on_new_record_groups(groups: list[Any]) -> None:
        await write(groups)
        seen.add(frozenset(world.opens(item)))
    world.trash.processor.on_new_record_groups = on_new_record_groups
    return seen


PRODUCTS = "org-1-product"      # the group they are in
BREAKS: list[Callable[[_Org], object]] = [
    lambda org: org.refused.update({"Case": NO_LINE}), lambda org: org.refused.update({"Product2": DOWN}),
    lambda org: setattr(org, "checks_left", 1),
]


class TestProducts:
    async def test_that_are_not_open_to_everybody_go_to_whom_salesforce_shows_them(self, world: _World) -> None:
        world.org.closed(BO, PRODUCT)
        await world.sync()
        assert world.opens(PRODUCT) == BOTH, "the sharing default opens them to all who may read products"

        world.org.sharing["Product2"] = "Private"
        await world.sync()
        assert world.opens(PRODUCT) == HERS
        world.org.levels.clear()
        await world.sync()
        assert world.opens(PRODUCT) == BOTH

        world.org.closed(BO, PRODUCT)
        world.org.sharing["Product2"] = "Read"
        await world.sync()
        assert world.opens(PRODUCT) == BOTH

    async def test_that_become_private_can_be_read_all_the_while(self, world: _World) -> None:
        await world.sync()
        seen = _readers_all_the_while(world, PRODUCT)
        world.org.sharing["Product2"] = "Private"
        await world.sync()

        assert seen == {frozenset(BOTH)}
        assert world.trash.group_readers(PRODUCTS) == set()
        assert world.opens(PRODUCT) == BOTH

    async def test_that_are_private_go_to_nobody_else_all_the_while(self, world: _World) -> None:
        world.org.sharing["Product2"] = "Private"
        world.org.closed(BO, PRODUCT)
        await world.sync()
        seen = _readers_all_the_while(world, PRODUCT)
        await world.sync()

        assert seen == {frozenset(HERS)}

    @pytest.mark.parametrize("breaks", BREAKS, ids=["the sync stops", "the products get no answer", "the allowance ends"])
    async def test_that_become_private_while_syncs_break_stay_with_who_reads_them(
        self, world: _World, breaks: Callable[[_Org], object],
    ) -> None:
        await world.sync()
        world.org.sharing["Product2"] = "Private"
        world.org.join(CY)
        for _ in range(3):
            breaks(world.org)
            await world.broken_sync(Exception)
            assert world.opens(PRODUCT) == BOTH

        world.org.refused.clear()
        world.org.checks_left = None
        world.org.closed(BO, PRODUCT)
        await world.sync()
        assert world.opens(PRODUCT) == {"ana", "cy"}

    @pytest.mark.parametrize("breaks", BREAKS[:2], ids=["the sync stops", "the products get no answer"])
    async def test_that_are_opened_while_syncs_break_stay_with_who_reads_them(
        self, world: _World, breaks: Callable[[_Org], object],
    ) -> None:
        world.org.sharing["Product2"] = "Private"
        world.org.join(CY)
        world.org.closed(BO, PRODUCT)
        await world.sync()
        assert world.opens(PRODUCT) == {"ana", "cy"}

        world.org.sharing["Product2"] = "Read"
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.held[CY] = ["service"]
        for _ in range(3):
            breaks(world.org)
            await world.broken_sync(Exception)
            assert world.opens(PRODUCT) == HERS, "nobody new, and Cy may read no product any more"

        world.org.refused.clear()
        await world.sync()
        assert world.opens(PRODUCT) == BOTH

    @pytest.mark.parametrize("sharing", ["Read", "Private"])
    @pytest.mark.parametrize("breaks", BREAKS[:2], ids=["the sync stops", "the products get no answer"])
    async def test_that_the_whole_organization_was_given_stay_with_who_may_read_them(
        self, world: _World, breaks: Callable[[_Org], object], sharing: str,
    ) -> None:
        """As an old version left them. Cy may read no products in Salesforce."""
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.join(CY, sets=("service",))
        await world.sync()
        everybody = Permission(entity_type=EntityType.ORG, type=PermissionType.READ)
        await world.trash.processor.on_new_record_groups([(world.connector._product_record_group(), [everybody])])
        assert world.opens(PRODUCT) == NOBODY, "by a grant to a person"

        world.org.sharing["Product2"] = sharing
        for _ in range(2):
            breaks(world.org)
            await world.broken_sync(Exception)
            assert world.opens(PRODUCT) == BOTH

        world.org.refused.clear()
        await world.sync()
        assert world.opens(PRODUCT) == BOTH

    async def test_that_are_opened_while_only_deals_get_no_answer_are_read_through_their_group(self, world: _World) -> None:
        world.org.sharing["Product2"] = "Private"
        world.org.closed(BO, PRODUCT)
        await world.sync()

        world.org.sharing["Product2"], world.org.refused["Opportunity"] = "Read", DOWN
        await world.broken_sync()
        assert world.opens(PRODUCT) == BOTH
        assert world.trash.readers(PRODUCT) == set(), "no grant of their own is left"

    @pytest.mark.parametrize(("answer", "left"), [(DOWN, BOTH), (TOO_SLOW, BOTH), ((400, "INVALID_FIELD"), HERS)])
    async def test_that_become_private_stay_with_a_person_until_there_is_an_answer_about_them(
        self, world: _World, answer: tuple[int, str], left: set[str],
    ) -> None:
        await world.sync()
        world.org.sharing["Product2"], world.org.no_answer = "Private", {BO: answer}
        for _ in range(2):
            await world.sync()
            assert world.opens(PRODUCT) == left
            assert world.opens(DEAL) == BOTH

        world.org.no_answer = {}
        world.org.closed(BO, PRODUCT)
        await world.sync()
        assert world.opens(PRODUCT) == HERS

    async def test_that_become_private_once_all_are_gone_leave_nobody_in_their_group(self, world: _World) -> None:
        """Who is left there would read the next product while it is synced."""
        await world.sync()
        assert world.trash.group_readers(PRODUCTS) == {_email(ANA), _email(BO)}

        for item in (DEAL, CASE, TASK, BOS_TASK, PRODUCT):
            world.delete(item)
        world.org.sharing["Product2"] = "Private"
        await world.sync()
        assert world.trash.group_readers(PRODUCTS) == set()

    async def test_need_the_right_to_read_products_all_the_same(self, world: _World) -> None:
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.join(CY, sets=("service",))
        world.org.sharing["Product2"] = "Private"
        await world.sync()

        assert world.opens(PRODUCT) == BOTH

    async def test_count_as_closed_where_salesforce_does_not_say_their_sharing_default(self, world: _World) -> None:
        world.org.refused["EntityDefinition"] = (400, "INVALID_TYPE")
        world.org.closed(BO, PRODUCT)
        await world.sync()

        assert world.opens(PRODUCT) == HERS

    async def test_that_are_closed_go_to_nobody_new_while_it_does_not_say_who_may_read_products(self, world: _World) -> None:
        world.org.sharing["Product2"] = "Private"
        await world.sync()
        assert world.opens(PRODUCT) == BOTH

        world.org.refused["PermissionSetAssignment"] = (400, "INVALID_TYPE")
        world.org.closed(BO, PRODUCT)
        world.org.join(CY)
        await world.sync()
        assert world.opens(PRODUCT) == HERS

    async def test_stay_as_they_are_while_it_gives_no_answer(self, world: _World) -> None:
        await world.sync()
        world.org.join(CY)
        world.org.refused["EntityDefinition"] = DOWN
        world.org.closed(BO, TASK)
        await world.sync()

        assert (world.opens(PRODUCT), world.opens(TASK)) == (BOTH, {"ana", "cy"})
        assert world.connector.kept_unread_access is True

    @pytest.mark.parametrize("answer", [DOWN, TOO_SLOW])
    @pytest.mark.parametrize(("sharing", "readers"), [("Private", HERS), ("Read", BOTH)], ids=["closed since", "still open"])
    async def test_that_are_new_meanwhile_open_to_nobody_until_it_says_to_whom(
        self, world: _World, sharing: str, readers: set[str], answer: tuple[int, str],
    ) -> None:
        await world.sync()
        world.org.sharing["Product2"], world.org.refused["EntityDefinition"] = sharing, answer
        world.org.add("Product2", VALVE)
        world.org.closed(BO, VALVE)
        for name, sync in (("Valve", world.sync), ("Valve", world.sync), ("Ball valve", world.sync), ("Ball valve", world.full_sync)):
            world.org.rows["Product2"][VALVE].update(Name=name, LastModifiedDate=_now(), SystemModstamp=_now())
            await sync()
            assert world.trash.row(VALVE)["recordName"] == name
            assert (world.opens(VALVE), world.opens(PRODUCT)) == (NOBODY, BOTH)

        world.org.refused.clear()
        await world.sync()
        assert (world.opens(VALVE), world.opens(PRODUCT)) == (readers, BOTH)

    async def test_stay_with_a_person_whose_access_could_not_be_worked_out(self, world: _World) -> None:
        """Cy may read no product any more."""
        world.org.sharing["Product2"] = "Private"
        world.org.join(CY)
        await world.sync()
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.held[CY] = ["service"]
        _crashes_for(world, BO, CY)
        world.org.closed(ANA, PRODUCT, DEAL)
        await world.sync()

        assert (world.opens(PRODUCT), world.opens(DEAL)) == (HIS, {"bo", "cy"})

    async def test_so_they_do_where_products_are_opened_and_get_no_answer(self, world: _World) -> None:
        """Nobody new reads them yet, so each goes on by what they hold themselves."""
        world.org.sharing["Product2"] = "Private"
        world.org.join(CY)
        await world.sync()
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.held[CY] = ["service"]
        world.org.sharing["Product2"], world.org.refused["Product2"] = "Read", DOWN
        _crashes_for(world, BO, CY)
        for _ in range(2):
            await world.broken_sync()
            assert world.opens(PRODUCT) == BOTH

    @pytest.mark.parametrize("refused", [_failed(400, "INVALID_FIELD"), _each_failed(400, "INVALID_FIELD")])
    async def test_it_refuses_to_answer_about_leave_all_other_access_followed(
        self, world: _World, refused: SalesforceResponse,
    ) -> None:
        *_, last = _many(world, 10)
        await world.sync()
        world.org.closed(last, DEAL)
        world.org.sharing["Product2"] = "Private"
        world.connector.UNANSWERED_AT_MOST = 1
        answer = world.org.composite

        async def composite(version: str, data: dict[str, Any]) -> SalesforceResponse:
            return refused if PRODUCT in str(data) else await answer(version, data)
        world.org.composite = composite
        await world.sync()

        assert world.opens(PRODUCT) == NOBODY
        assert last not in world.opens(DEAL)
        assert BOTH < world.opens(DEAL)

    @pytest.mark.parametrize("over", [{"expired": True}, {"for_a_session": True}])
    async def test_a_permission_set_not_in_force_opens_none(self, world: _World, over: dict[str, bool]) -> None:
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.sets["guest"] = _Set(**over)
        world.org.join(CY, sets=("service", "guest"))
        await world.sync()

        assert world.opens(PRODUCT) == BOTH


class TestASyncThatBreaks:
    @pytest.mark.parametrize("answer", [NO_LINE, DOWN])
    async def test_still_takes_what_salesforce_took_and_gives_nothing_it_half_read(
        self, world: _World, answer: tuple[int | None, str],
    ) -> None:
        """The cases get no answer: without a line the sync stops, otherwise it goes on, and the tasks wait for them."""
        await world.sync()
        world.org.closed(ANA, DEAL, CASE, TASK)
        world.org.join(CY)
        world.org.refused["Case"] = answer
        await world.broken_sync(Exception)

        assert (world.opens(DEAL), world.opens(CASE), world.opens(TASK)) == (HIS if answer is NO_LINE else {"bo", "cy"}, HIS, HIS)

        del world.org.refused["Case"]
        await world.sync()
        assert (world.opens(DEAL), world.opens(CASE), world.opens(TASK)) == ({"bo", "cy"},) * 3

    @pytest.mark.parametrize("pauses", [(7, 7, 7), (21,)], ids=["for weeks", "after weeks without one"])
    async def test_early_leaves_tasks_open_in_an_org_without_rules(
        self, world: _World, clock: _Clock, pauses: tuple[int, ...],
    ) -> None:
        """It asks itself for the field rights, without which no rules prove nothing."""
        await world.sync()
        world.told()
        world.connector._sync_accounts.side_effect = SalesforceRequestFailed(None, None)
        for days in pauses:
            clock.go(days)
            await world.broken_sync(SalesforceRequestFailed)
            assert (world.opens(TASK), world.opens(BOS_TASK)) == (BOTH, BOTH)
            assert (world.told(), world.card()) == (["sync failed"], {})

        world.org.rules = [_rule()]
        await world.broken_sync(SalesforceRequestFailed)
        assert (world.opens(TASK), world.opens(BOS_TASK)) == (HERS, BOTH)

    @pytest.mark.parametrize("refused", [{"FieldPermissions": NO_RIGHT}, {"ObjectPermissions": DOWN}])
    async def test_early_does_not_take_no_rules_for_an_answer_without_that_proof(
        self, world: _World, clock: _Clock, refused: dict[str, tuple[int, str]],
    ) -> None:
        await world.sync()
        world.connector._sync_accounts.side_effect = SalesforceRequestFailed(None, None)
        world.org.refused.update(refused)
        clock.go(13.9)
        await world.broken_sync(SalesforceRequestFailed)
        assert world.opens(TASK) == BOTH

        clock.go(0.2)
        await world.broken_sync(SalesforceRequestFailed)
        assert (world.opens(TASK), world.opens(DEAL)) == (NOBODY, BOTH)
        assert world.card()[ITEM][0] == "error"

    async def test_for_a_refusal_takes_no_other_answer_for_one(self, world: _World) -> None:
        """The list of who sees all data is cut short. Di opens Ana's task only by being on it."""
        world.org.sets["admin"], world.org.rules = _Set(everything=True), [_rule()]
        world.org.join(DI, role=WEST, sets=("admin",))
        await world.sync()
        assert world.opens(TASK) == {"ana", "di"}

        world.connector._sync_accounts.side_effect = SalesforceRequestFailed(403, [{"errorCode": "INSUFFICIENT_ACCESS"}])
        world.org.cut_short = "SELECT AssigneeId FROM PermissionSetAssignment WHERE PermissionSet.PermissionsViewAllData"
        await world.broken_sync(SalesforceRequestFailed)
        assert world.opens(TASK) == {"ana", "di"}

    async def test_closes_a_private_file_to_whom_it_is_no_longer_shared_with(self, world: _World) -> None:
        private = {"SharingPrivacy": "P", "OwnerId": ANA}
        links = world.org.rows["ContentDocumentLink"]
        links[f"{NOTES}-{TASK}"]["ContentDocument"] = private
        world.org.add("ContentDocumentLink", f"{NOTES}-{BO}", ContentDocumentId=NOTES, LinkedEntityId=BO,
                      LinkedEntity={"Type": "User"}, ContentDocument=private)
        await world.sync()
        assert world.opens(world.task_file) == BOTH

        del links[f"{NOTES}-{BO}"]
        world.org.refused["Case"] = NO_LINE
        await world.broken_sync(Exception)

        assert world.opens(world.task_file) == HERS

    async def test_opens_to_nobody_what_was_deleted_and_to_the_others_what_they_may(self, world: _World) -> None:
        """Salesforce says nothing of a deleted record. Here it does not say either what was deleted."""
        await world.sync()
        world.delete(BOS_TASK)
        world.org.closed(ANA, DEAL)
        world.org.s_object_get_deleted = AsyncMock(return_value=_failed(*NO_LINE))
        await world.broken_sync(Exception)

        assert (world.opens(BOS_TASK), world.opens(DEAL), world.opens(TASK)) == (NOBODY, HIS, BOTH)

    @pytest.mark.parametrize(("answer", "said"), [(NO_LINE, "Access taken away"), (DOWN, "A share removed in Salesforce may")])
    async def test_before_it_knows_who_reads_the_private_files_says_so(
        self, world: _World, answer: tuple[int | None, str], said: str,
    ) -> None:
        await world.sync()
        world.org.closed(ANA, DEAL)
        world.org.refused["ContentDocumentLink"] = answer
        await world.broken_sync(Exception)

        assert world.opens(DEAL) == HIS
        world.told()
        assert said in world.messages

    async def test_lets_nobody_new_read_the_products_it_could_not_read(self, world: _World) -> None:
        await world.sync()
        world.org.join(CY)
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.held[BO] = ["service"]
        world.org.refused["Product2"] = DOWN
        await world.broken_sync()

        assert (world.opens(PRODUCT), world.opens(DEAL)) == (HERS, {"ana", "bo", "cy"})
        assert "nobody new gets access" in world.notices()

    @pytest.mark.parametrize(("before", "price", "readers"), [("ReadSelect", 99.5, BOTH), ("Private", None, {"ana", "bo", "cy"})])
    async def test_lets_nobody_new_read_a_price_it_could_not_tell_who_may_see(
        self, world: _World, before: str, price: float | None, readers: set[str],
    ) -> None:
        """Salesforce says it again by the time the readers of the products are written."""
        vars(world.connector).pop("_fetch_standard_pricebook_prices")
        world.org.add("PricebookEntry", "01u000000000001AAA", Product2Id=PRODUCT, UnitPrice=99.5)
        world.org.sharing["Pricebook2"] = before
        await world.sync()
        world.org.sharing["Pricebook2"], world.org.refused["EntityDefinition"] = "Private", DOWN
        world.org.join(CY)
        write_readers, stored = world.connector._follow_access, []

        async def once_it_answers(api_version: str) -> None:
            stored.append(world.stored(PRODUCT).get("listPrice"))
            world.org.refused.clear()
            await write_readers(api_version)
        world.connector._follow_access = once_it_answers
        await world.sync()
        assert (stored, world.opens(PRODUCT)) == ([price], readers)

        await world.sync()
        assert (world.opens(PRODUCT), world.stored(PRODUCT).get("listPrice")) == ({"ana", "bo", "cy"}, None)

    @pytest.mark.parametrize("answer", [DOWN, TOO_SLOW])
    @pytest.mark.parametrize(("unread", "opened"), [
        ("Account", set()), ("Product2", {DEAL, CASE}), ("Opportunity", {CASE}), ("Case", {DEAL}),
        ("Task", set()),  # deals and cases ask which calls were logged on them
        *dict.fromkeys(("EntityDefinition", "PricebookEntry", "OpportunityLineItem"), {DEAL, CASE, TASK}).items(),
    ])
    async def test_shows_nobody_new_what_is_hidden_from_them_since(
        self, world: _World, unread: str, opened: set[str], answer: tuple[int, str],
    ) -> None:
        """Neither in the kind it could not read nor in those that wait for it: what is indexed of them still says it."""
        vars(world.connector).pop("_fetch_standard_pricebook_prices")
        await world.sync()
        world.trash.settle()
        world.org.sets["service"] = _Set(shows=EVERY_FIELD - {f"{kind}.Description" for kind in ("Opportunity", "Case", "Task")})
        world.org.join(CY, sets=("service",))
        world.org.rows["Product2"][PRODUCT]["SystemModstamp"] = _now()
        world.org.asked.clear()
        if unread == "Account":
            world.connector._sync_accounts.side_effect = SalesforceRequestFailed(answer[0], [{"errorCode": answer[1]}])
        else:
            world.org.refused[unread] = answer
        with contextlib.suppress(IncompleteSyncError):
            await world.connector.run_sync()

        assert unread == "Account" or world.org.asked_for(unread)
        assert {record for record in (DEAL, CASE, TASK) if "cy" in world.opens(record)} == opened
        assert all(world.read_again(record) for record in opened)

        world.org.refused.clear()
        world.connector._sync_accounts.side_effect = None
        await world.sync()
        for record in (DEAL, CASE, TASK):
            assert "cy" in world.opens(record)
            assert world.trash.indexed_again(record), "by its step, or as soon as the old text was taken out of search"

    async def test_for_good_at_the_products_opens_what_waits_for_them_to_who_may(self, world: _World) -> None:
        """They would wait for good as well."""
        await world.sync()
        world.org.refused["Product2"] = (400, "INVALID_TYPE")
        world.org.join(CY)
        await world.broken_sync()

        assert world.opens(TASK) == {"ana", "bo", "cy"}

    async def test_opens_an_account_it_could_not_read_to_nobody_new(self, world: _World) -> None:
        await world.trash.processor.on_new_record_groups([(RecordGroup(
            name="Acme", external_group_id=ACME, group_type=RecordGroupType.SALESFORCE_ORG,
            connector_name=Connectors.SALESFORCE, connector_id=CONNECTOR_ID), [])])
        await world.sync()
        assert world.trash.group_readers(ACME) == {_email(ANA), _email(BO)}

        world.org.join(CY)
        world.org.closed(BO, ACME)
        world.connector._sync_accounts.side_effect = SalesforceRequestFailed(*DOWN)
        await world.broken_sync()
        assert world.trash.group_readers(ACME) == {_email(ANA)}

        world.connector._sync_accounts.side_effect = None
        await world.sync()
        assert world.trash.group_readers(ACME) == {_email(ANA), _email(CY)}

    @pytest.mark.parametrize("refused", ["OpportunityLineItem", "Product2"])
    async def test_for_good_at_one_object_gives_the_others_their_readers(self, world: _World, refused: str) -> None:
        """The connected user may not read the products of a deal, or no products."""
        world.org.refused[refused] = (400, "INVALID_TYPE")
        for _ in range(2):
            await world.broken_sync()
            assert world.opens(DEAL) == BOTH
        world.add_deal(NEW_DEAL)
        await world.broken_sync()

        assert world.opens(NEW_DEAL) == BOTH

    async def test_for_good_at_the_deals_keeps_following_who_opens_those_it_has(self, world: _World) -> None:
        await world.sync()
        world.org.refused["Opportunity"] = (400, "INVALID_FIELD")
        world.org.closed(ANA, DEAL)
        world.org.join(CY)
        await world.broken_sync()

        assert world.opens(DEAL) == {"bo", "cy"}

    @pytest.mark.parametrize(("answer", "error"), [(SPENT, "limit"), ((401, "INVALID_SESSION_ID"), "reconnected")])
    async def test_as_salesforce_answers_nothing_keeps_access_and_says_so(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, answer: tuple[int, str], error: str,
    ) -> None:
        monkeypatch.setattr(connector_module, "switched_off_after_rejection", AsyncMock(return_value=False))
        await world.sync()
        world.org.closed(ANA, DEAL)
        asked = world.org.composites
        world.org.refused["Product2"] = answer
        await world.broken_sync(Exception)

        assert world.opens(DEAL) == BOTH
        assert world.org.composites == asked
        [title] = world.told()
        assert error in title
        assert "Access taken away in Salesforce since the last complete sync may still apply" in world.messages

    async def test_tells_it_for_each_new_reason_and_again_after_a_day(
        self, world: _World, clock: _Clock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        switched_off = AsyncMock(return_value=False)
        monkeypatch.setattr(connector_module, "switched_off_after_rejection", switched_off)
        await world.sync()

        world.org.refused["Product2"] = SPENT
        await world.broken_sync(Exception)
        assert len(world.told()) == 1
        clock.go(0.5)
        await world.broken_sync(Exception)
        assert world.told() == [], "the same reason"

        world.org.refused["Product2"] = (401, "INVALID_SESSION_ID")
        switched_off.return_value = True      # the platform told that it turned the connector off, not what follows for access
        await world.broken_sync(Exception)
        assert world.told() == ["access may be out of date"]

        clock.go(1)
        await world.broken_sync(Exception)
        assert world.told() == ["access may be out of date"]

    async def test_for_two_reasons_in_turns_tells_each_once_a_day(
        self, world: _World, clock: _Clock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(connector_module, "switched_off_after_rejection", AsyncMock(return_value=False))
        await world.sync()
        for answer in (SPENT, (401, "INVALID_SESSION_ID")) * 6:
            world.org.refused["Product2"] = answer
            await world.broken_sync(Exception)
            clock.go(0.05)
        assert len(world.told()) == 2

        clock.go(0.5)
        await world.broken_sync(Exception)
        assert world.told() == ["needs to be reconnected"]

    async def test_is_told_again_until_the_notice_was_sent(self, world: _World) -> None:
        vars(world.connector).pop("_notify")      # the real one
        send = world.connector.notify_and_wait = AsyncMock(
            side_effect=[RuntimeError, NotificationOutcome.FAILED, NotificationOutcome.SENT])
        world.org.refused["Product2"] = SPENT
        for _ in range(4):
            await world.broken_sync(Exception)

        assert send.await_count == 3

    async def test_asks_nothing_more_once_its_checks_get_no_answer(self, world: _World) -> None:
        await world.sync()
        world.org.closed(ANA, DEAL)
        world.org.refused["Case"], world.org.no_answer = NO_LINE, {ANA: SPENT, BO: SPENT}
        world.org.asked.clear()
        await world.broken_sync(Exception)

        assert world.opens(DEAL) == BOTH
        assert world.org.asked_for("ContentDocumentLink") == 0, "who reads the private files"
        world.told()
        assert "Access taken away" in world.messages

    async def test_says_nothing_of_access_it_did_follow(self, world: _World) -> None:
        await world.sync()
        world.org.refused["Case"] = NO_LINE
        await world.broken_sync(Exception)

        assert world.told() == ["sync failed"]
        assert "Access taken away" not in world.messages

    @pytest.mark.parametrize("answer", [SPENT, NO_LINE])
    async def test_without_a_licence_asks_and_says_nothing_of_access(
        self, world: _World, answer: tuple[int | None, str],
    ) -> None:
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        await world.sync()
        world.told()
        world.org.asked.clear()
        deleted = world.org.s_object_get_deleted = AsyncMock()
        world.org.refused["Product2"] = answer
        await world.broken_sync(Exception)

        assert " FROM Product2" in world.org.asked[-1], "nothing is asked after the stop"
        deleted.assert_not_awaited()
        assert world.org.composites == 0
        assert len(world.told()) == 1
        assert "Access taken away" not in world.messages

    async def test_without_a_licence_says_no_more_than_the_platform_when_it_was_turned_off(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(connector_module, "switched_off_after_rejection", AsyncMock(return_value=True))
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        world.org.refused["Product2"] = (401, "INVALID_SESSION_ID")
        await world.broken_sync(Exception)

        assert world.told() == []

    async def test_that_cannot_look_up_the_licence_warns_all_the_same(self, world: _World) -> None:
        world.trash.processor.skips_permission_writes = AsyncMock(side_effect=RuntimeError)
        await world.broken_sync(RuntimeError)

        assert world.told() == ["sync failed"]
        assert "Access taken away" in world.messages

    @pytest.mark.parametrize("unlicensed", [False, True])
    async def test_that_cannot_even_start_says_so_too(self, world: _World, *, unlicensed: bool) -> None:
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=unlicensed)
        await world.connector.on_background_init_failed(None)

        assert world.told() == ["could not start"]
        assert ("Access taken away" in world.messages) is not unlicensed


class TestAFrozenLogin:
    """Ana has two logins with one address, and the one PipesHub is linked to gets frozen. She still signs in with the other.
    Salesforce goes on saying what the frozen one may open: a deal, the products and a private file."""

    @pytest.fixture
    def anas(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> _World:
        """With the connector's own user step."""
        vars(world.connector).pop("_sync_user_list")
        del world.trash.processor.get_all_app_users
        monkeypatch.setattr(TrashStore, "get_app_users", _one_link_each)
        world.org.join(ANAS_OTHER_LOGIN)
        world.org.rows["User"][ANAS_OTHER_LOGIN]["Email"] = _email(ANA)
        world.org.sets["service"] = _Set(reads=("Case", "Opportunity", "Contact"))
        world.org.held[ANA] = ["service"]
        world.org.closed(ANA, DEAL, NEW_DEAL)
        world.org.rows["ContentDocumentLink"][f"{NOTES}-{TASK}"]["ContentDocument"] = {
            "SharingPrivacy": "P", "OwnerId": ANAS_OTHER_LOGIN}
        return world

    @staticmethod
    def _opens(world: _World) -> tuple[set[str], ...]:
        return world.opens(DEAL), world.opens(PRODUCT), world.opens(world.task_file)

    @pytest.mark.parametrize("full", [False, True], ids=["normal", "full"])
    async def test_opens_nothing_again_while_salesforce_does_not_say_who_is_frozen(self, anas: _World, *, full: bool) -> None:
        await anas.sync()
        [hers] = [user for user in await anas.trash.processor.get_all_app_users(CONNECTOR_ID) if user.email == _email(ANA)]
        assert hers.source_user_id == ANAS_OTHER_LOGIN
        assert self._opens(anas) == (BOTH, BOTH, HERS)

        anas.org.frozen.add(ANAS_OTHER_LOGIN)
        await anas.sync()
        assert self._opens(anas) == (HIS, HIS, NOBODY)

        anas.org.refused["UserLogin"] = NO_RIGHT
        sync = anas.full_sync if full else anas.sync
        await sync()
        assert self._opens(anas) == (HIS, HIS, NOBODY)
        anas.add_deal(NEW_DEAL)
        await sync()
        assert (self._opens(anas), anas.opens(NEW_DEAL)) == ((HIS, HIS, NOBODY), HIS)

        anas.org.refused.clear()
        anas.org.frozen.clear()
        await anas.sync()
        assert (self._opens(anas), anas.opens(NEW_DEAL)) == ((BOTH, BOTH, HERS), BOTH)

    @pytest.mark.parametrize("answer", [DOWN, NO_RIGHT])
    @pytest.mark.parametrize("stopped", ["frozen", "switched off"])
    async def test_takes_nothing_the_other_one_shows_her(self, anas: _World, stopped: str, answer: tuple[int, str]) -> None:
        """While Salesforce does not say who is frozen, she is asked about with the one that works."""
        anas.org.held[ANA] = ["sales"]
        anas.org.levels.clear()
        await anas.sync()
        if stopped == "frozen":
            anas.org.frozen.add(ANAS_OTHER_LOGIN)
            await anas.sync()
        else:
            del anas.org.held[ANAS_OTHER_LOGIN]
            anas.org.rows["User"][ANAS_OTHER_LOGIN].update(IsActive=False, LastModifiedDate=_now(), SystemModstamp=_now())

        anas.org.refused["UserLogin"] = answer
        for sync in (anas.sync, anas.full_sync):
            await sync()
            assert self._opens(anas)[:2] == (BOTH, BOTH)
            assert anas.opens(CASE) == anas.opens(TASK) == BOTH
        anas.org.closed(ANA, CASE)
        anas.org.closed(BO, DEAL)
        await anas.sync()
        assert (anas.opens(CASE), anas.opens(DEAL)) == (HIS, HERS)

    async def test_that_was_never_linked_is_not_asked_meanwhile(self, anas: _World) -> None:
        """The linked one works, so she is asked about with that one alone: the other may be frozen since."""
        anas.org.closed(ANAS_OTHER_LOGIN, CASE)
        await anas.sync()
        assert anas.opens(CASE) == anas.opens(DEAL) == BOTH

        anas.org.frozen.add(ANA)
        anas.org.refused["UserLogin"] = DOWN
        for sync in (anas.sync, anas.full_sync):
            await sync()
            assert (anas.opens(CASE), anas.opens(DEAL)) == (HIS, BOTH)

    async def test_that_is_her_only_one_takes_her_access_for_as_long(self, world: _World, anas: _World) -> None:
        """Nobody is linked to it any more. Once it may sign in again she is, and has it back."""
        del anas.org.rows["User"][ANA], anas.org.held[ANA]
        await anas.sync()
        assert self._opens(anas) == (BOTH, BOTH, HERS)

        anas.org.frozen.add(ANAS_OTHER_LOGIN)
        await anas.sync()
        anas.org.refused["UserLogin"] = NO_RIGHT
        await anas.sync()
        assert self._opens(anas) == (HIS, HIS, NOBODY)

        anas.org.refused.clear()
        anas.org.frozen.clear()
        await anas.sync()
        assert self._opens(anas) == (BOTH, BOTH, HERS)


class TestTheChecksOfEachPerson:
    """Who opens what is asked per person, five at a time."""

    async def test_end_once_the_allowance_is_used_up(self, world: _World) -> None:
        """Ana's is the last one answered. At most ten more requests are sent."""
        _many(world)
        world.org.rules = [_rule()]
        await world.sync()
        world.told()
        world.org.closed(ANA, CASE, DEAL)
        world.org.closed(BO, CASE, DEAL)
        world.org.checks_left = 1
        await world.broken_sync()

        assert 0 < world.org.refusals <= 10
        for record in (CASE, DEAL):
            assert "ana" not in world.opens(record)
            assert "bo" in world.opens(record), "kept, as nobody said otherwise"
        assert "limit reached" in world.told()[0]
        assert "Access taken away" in world.messages

    @pytest.mark.parametrize(("instead", "at_most"), [
        (_failed(*DOWN), 20), (_each_failed(*DOWN), 20), (ConnectionError("reset"), 20), (_each_failed(*SPENT), 5),
    ], ids=["the request", "each question in it", "the line", "the allowance, told for each question"])
    async def test_end_where_salesforce_answers_nobody(
        self, world: _World, instead: SalesforceResponse | Exception, at_most: int,
    ) -> None:
        people = _many(world)
        await world.sync()
        world.org.composites, world.org.no_answer = 0, dict.fromkeys([ANA, BO, *people], DOWN)
        world.org.closed(ANA, DEAL)
        ask = world.org.composite

        async def composite(version: str, data: dict[str, Any]) -> SalesforceResponse:
            answer = await ask(version, data)
            if answer.success:      # what is under a deal
                return answer
            if isinstance(instead, Exception):
                raise instead
            return instead
        world.org.composite = composite
        await world.broken_sync()

        assert 0 < world.org.composites <= at_most
        assert "ana" in world.opens(DEAL)
        world.told()
        assert "Access taken away" in world.messages

    async def test_go_on_where_some_are_answered(self, world: _World) -> None:
        people = _many(world)
        await world.sync()
        world.org.no_answer = dict.fromkeys(people[::2], DOWN)
        world.org.closed(ANA, DEAL)
        await world.sync()

        assert "ana" not in world.opens(DEAL)

    async def test_cost_no_call_per_person_for_a_rule(self, world: _World) -> None:
        tasks = [f"00T0000001{n:05}AAA" for n in range(520)]
        for task in tasks:
            world.add_task(task, ANA)
        for person in _many(world, 520):      # they open nothing: the store in memory is slow with many grants
            world.org.closed(person, DEAL, CASE, TASK, BOS_TASK, *tasks)

        async def calls() -> int:
            await world.sync()
            world.org.asked, world.org.composites = [], 0
            await world.sync()
            return world.org.composites + sum(" FROM UserRecordAccess" not in q for q in world.org.asked)
        without = await calls()
        assert (world.org.asked_for("RestrictionRule"), world.org.asked_for("EntityDefinition")) == (2, 1)

        world.org.rules = [_rule()]
        # Before the checks and after them: who sees all data; of 500 people at a time their role and their id, and of 500
        # tasks the owner.
        assert await calls() == without + 2 * (1 + 2 + 2 + 2)
        assert (world.org.asked_for("RestrictionRule"), world.org.asked_for("EntityDefinition")) == (2, 1)
