# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Which tasks a Salesforce restriction rule leaves a person: what is certain follows the rule, what is not is hidden.

The texts of the rules are written as Salesforce gives them back, which is as somebody typed them. What it makes of ids
with commas, of capitals and of empty lookups is as a live org answered, and so is that a rule can name a custom permission.
"""

from __future__ import annotations

import random
import re
from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.sources.salesforce.api_errors import SalesforceRequestFailed
from app.ee.permission_sync.salesforce_restriction_rules import (
    TaskAccess,
    same,
    task_rules,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable

ANA, BO = "005000000000001AAA", "005000000000002AAA"
EAST, WEST = "00E000000000001EAA", "00E000000000002EAA"
HERS, HIS, QUEUED, QUEUE = "00T000000000001EAA", "00T000000000002EAA", "00T000000000003EAA", "00G000000000001EAA"
ALL = {HERS, HIS, QUEUED}
SEES_OWN, OTHER_PERMISSION, GROUP = "0CP000000000001AAA", "0CP000000000002AAA", "0PG000000000001AAA"
ITS_SET, GROUPS_OWN_SET, OTHER_SET = "0PS000000000001AAA", "0PS000000000002AAA", "0PS000000000003AAA"
MUTING_SET = "0QM000000000001AAA"

USERS: dict[str, dict[str, Any]] = {
    ANA: {"UserRoleId": EAST, "Department": "Sales", "Division": None, "IsActive": True, "Level__c": 1.0, "Quota__c": 50.0,
          "Secret__c": "******1234", "Nickname__c": "Ana", "Team__c": "North", "Region__c": "apac_1", "Manager": None,
          "Profile": {"UserType": "Standard"}},
    BO: {"UserRoleId": WEST, "Department": "sales", "Division": "A, B", "IsActive": True, "Level__c": 2.0, "Quota__c": 50.0,
         "Secret__c": "******1234", "Nickname__c": "Bo", "Team__c": "North", "Region__c": "emea_1",
         "Manager": {"Department": "Board"}, "Profile": {"UserType": "Partner"}},
}
TASKS: dict[str, dict[str, Any]] = {
    HERS: {"OwnerId": ANA, "Owner": {"UserRoleId": EAST}, "Subject": "Call", "IsClosed": False, "Effort__c": 1,
           "Topics__c": "Price;Legal", "Where__c": None, "Mine__c": True, "Code__c": "ab", "Status": "open_1"},
    HIS: {"OwnerId": BO, "Owner": {"UserRoleId": WEST}, "Subject": "Visit", "IsClosed": True, "Effort__c": 2.5,
          "Topics__c": "Price", "Where__c": "Bonn", "Mine__c": True, "Code__c": "AB", "Status": "done_1"},
    QUEUED: {"OwnerId": QUEUE, "Owner": None, "Subject": "Write", "IsClosed": False, "Effort__c": 0,
             "Topics__c": None, "Where__c": None, "Mine__c": True, "Code__c": None, "Status": "open_1"},
}


def _described(name: str, kind: str, **more: object) -> dict[str, Any]:
    return {"name": name, "type": kind, "relationshipName": None, "referenceTo": [], "calculated": False, "encrypted": False,
            "caseSensitive": False, **more}


def _entries(**labels: str) -> dict[str, Any]:
    """The entries of a picklist: what each stores, and the label people see."""
    return {"picklistValues": [{"value": value, "label": label, "active": True} for value, label in labels.items()]}


DESCRIBED = {
    "User": [
        _described("Id", "id"), _described("UserRoleId", "reference", relationshipName="UserRole", referenceTo=["UserRole"]),
        _described("Department", "string"), _described("Division", "string"), _described("IsActive", "boolean"),
        _described("Level__c", "double"), _described("Quota__c", "percent"), _described("Secret__c", "encryptedstring"),
        _described("Nickname__c", "string", encrypted=True), _described("Team__c", "string", calculated=True),
        _described("ProfileId", "reference", relationshipName="Profile", referenceTo=["Profile"]),
        _described("ManagerId", "reference", relationshipName="Manager", referenceTo=["User"]),
        _described("Region__c", "picklist", **_entries(emea_1="Europe", apac_1="Asia")),
    ],
    "Profile": [_described("UserType", "picklist", **_entries(Standard="Standard", Partner="Partner"))],
    "Task": [
        _described("Id", "id"), _described("OwnerId", "reference", relationshipName="Owner", referenceTo=["Group", "User"]),
        _described("Subject", "combobox"), _described("IsClosed", "boolean"), _described("Effort__c", "double"),
        _described("Topics__c", "multipicklist"), _described("Where__c", "string"), _described("ActivityDate", "date"),
        _described("WhatId", "reference", relationshipName="What", referenceTo=["Account", "Opportunity"]),
        _described("Mine__c", "boolean", calculated=True), _described("Code__c", "string", caseSensitive=True),
        _described("Status", "picklist", **_entries(open_1="Open", done_1="Completed")),
    ],
}


class _Org:
    """Answers the queries of ``TaskAccess`` by the object they name."""

    def __init__(self) -> None:
        self.users, self.tasks = dict(USERS), dict(TASKS)
        self.see_all: set[str] = set()
        # By object, the rows about who holds the custom permission See_own. Nobody does, but one set gives another one.
        self.setup: dict[str, list[dict[str, Any]]] = {
            "CustomPermission": [{"Id": SEES_OWN, "DeveloperName": "See_own", "NamespacePrefix": None}],
            "SetupEntityAccess": [{"ParentId": OTHER_SET, "SetupEntityId": OTHER_PERMISSION}],
            "PermissionSetAssignment": [],
        }
        self.refused: dict[str, int | None] = {}      # a word of the query -> the status of its refusal, None: no answer
        self.asked: list[str] = []

    def rows(self, soql: str) -> AsyncIterator[list[dict[str, Any]]]:
        async def pages() -> AsyncIterator[list[dict[str, Any]]]:
            self.asked.append(soql)
            for word, status in self.refused.items():
                if word in soql:
                    raise SalesforceRequestFailed(status, '[{"errorCode": "INVALID_FIELD", "message": "no"}]')
            if "PermissionsViewAllData" in soql:
                yield [{"AssigneeId": person} for person in sorted(self.see_all)]
                return
            setup = re.search(r" FROM (\w+)", soql)[1]
            if setup in self.setup:
                yield self._of_the_setup(setup, soql)
                return
            rows = self.users if " FROM User " in soql else self.tasks
            for row_id in re.findall(r"'(\w+)'", soql):
                if row_id in rows:
                    yield [{"Id": row_id, **rows[row_id]}]
        return pages()

    def _of_the_setup(self, sobject: str, soql: str) -> list[dict[str, Any]]:
        rows = self.setup[sobject]
        for name, values in re.findall(r"(\w+) (?:=|IN) ('\w+'|\([^)]*\))", soql):
            wanted = {value.lower() for value in re.findall(r"'(\w+)'", values)}
            rows = [row for row in rows if str(row[name]).lower() in wanted]
        if "(ExpirationDate = null OR ExpirationDate > 2" in soql:
            rows = [row for row in rows if not row["expired"]]
        return rows[:1] if soql.endswith(" LIMIT 1") else rows

    def give(self, permission_set: str) -> None:
        """The set gives the custom permission."""
        self.setup["SetupEntityAccess"].append({"ParentId": permission_set, "SetupEntityId": SEES_OWN})

    def assign(
        self, person: str, permission_set: str, *, group: str | None = None, expired: bool = False, in_a_session: bool = False,
    ) -> None:
        """Who is in a group of sets is assigned the group's own set."""
        self.setup["PermissionSetAssignment"].append({
            "AssigneeId": person, "PermissionSetId": permission_set, "PermissionSetGroupId": group, "expired": expired,
            "PermissionSet": {"HasActivationRequired": in_a_session}})

    async def describe(self, sobject: str) -> dict[str, Any] | None:
        return {"fields": DESCRIBED[sobject]} if sobject in DESCRIBED else None


def _rule(user: str | None, record: str | None, **over: object) -> dict[str, Any]:
    return {"Id": "0wZ000000000001AAA", "DeveloperName": "Own_tasks", "IsActive": True, "TargetEntity": "Task",
            "EnforcementType": "Restrict", "UserCriteria": user, "RecordFilter": record, **over}


async def _access(org: _Org, *rules: dict[str, Any], tasks: Iterable[str] = tuple(ALL)) -> TaskAccess:
    access = TaskAccess(task_rules(rules), org.rows, org.describe)
    await access.read([ANA, BO], sorted(tasks))
    return access


def _left(access: TaskAccess, *accounts: str) -> set[str]:
    left = access.left_to(*accounts)
    return ALL if left is None else set(left)


FOR_BO, OWN = f"$User.UserRoleId = '{WEST}'", "OwnerId = $User.Id"


@pytest.mark.parametrize(("user", "record", "anas", "bos"), [
    (FOR_BO, OWN, ALL, {HIS}),
    (f"$User.UserRoleId='{WEST[:15]}'", "OwnerId=$User.Id", ALL, {HIS}),
    (FOR_BO, "$User.Id = OwnerId", ALL, {HIS}),
    (f"$user.userroleid = '{WEST}'", "ownerid = $user.id", ALL, {HIS}),
    (f"$User.Id = '{BO[:15]}'", f"OwnerId = '{ANA[:15]}'", ALL, {HERS}),
    (f"$User.UserRoleId = '{QUEUE},{ANA}'", OWN, ALL, ALL),
    (FOR_BO, f"OwnerId = '{ANA},{BO}'", ALL, set()),
    (FOR_BO, f"OwnerId = '{ANA}, {BO}'", ALL, set()),
    ("$User.IsActive = true", "Owner:User.UserRoleId = $User.UserRoleId", {HERS}, {HIS}),
    (FOR_BO, f"Owner:User.UserRoleId = '{EAST}'", ALL, {HERS}),
    ("$User.IsActive = false", OWN, ALL, ALL),
    (FOR_BO, "IsClosed = false", ALL, {HERS, QUEUED}),
    ("$User.Level__c = 2", "Effort__c = $User.Level__c", ALL, set()),
    ("$User.Level__c = 1.0", "Effort__c = 1", {HERS}, ALL),
    ("$User.Profile.UserType = 'Partner'", "Subject = 'Visit'", ALL, {HIS}),
    (FOR_BO, "Subject = 'vISIT'", ALL, {HIS}),
    ("$User.Division = 'A, B'", OWN, ALL, {HIS}),
    ("$User.Department = 'Sales, B'", OWN, ALL, ALL),
    ("$User.Region__c = 'emea_1'", "Status = 'open_1'", ALL, {HERS, QUEUED}),
], ids=["own tasks", "id of 15, no blanks", "sides swapped", "other capitals", "ids of 15", "a list nobody is on",
        "two owners", "two owners, a blank", "the owner's role", "a queue has no role", "nobody", "a flag", "numbers", "a number",
        "a text", "a text in other capitals", "a text with a comma", "another with a comma", "what entries of picklists store"])
async def test_each_person_keeps_the_tasks_the_rule_leaves_them(user: str, record: str, anas: set[str], bos: set[str]) -> None:
    access = await _access(_Org(), _rule(user, record))

    assert (_left(access, ANA), _left(access, BO)) == (anas, bos)
    assert (access.unclear, access.unseen) == (set(), False)


CANNOT_BE_WORKED_OUT_OF_A_TASK = [
    "Subject = 'it, \"x\"'", 'Subject = "Call"', "Subject != 'Call'", "Subject == 'Call'", "Subject LIKE 'C%'",
    "OwnerId = $User.Id AND IsClosed = false", "$Permission.See = true", "Who:Contact.AccountId = $User.AccountId",
    "ISPICKVAL(Status, 'Open')", "$User.Id = $User.ManagerId", "OwnerId = CreatedById", "Subject = 'it\\'s'", "Subject = null",
    "Subject = 5", "Subject = 'a;b'", "OwnerId = 'Ana'", f"OwnerId = '{ANA},Bo'", f"OwnerId = '{ANA[:15]}AAB'", "OwnerId =", "", None,
    # By the type of the field: what the API answers need not be what the rule compares, or what the person would get.
    "Mine__c = true", "Topics__c = 'Price'", "ActivityDate = 2027-01-01", "Effort__c = $User.Quota__c", "Subject = $User.Id",
    "Unknown__c = true", "Owner.Name = 'Ana'",
    # The label of an entry, which stores another text.
    "Status = 'Completed'",
]


@pytest.mark.parametrize("record", CANNOT_BE_WORKED_OUT_OF_A_TASK)
async def test_of_a_record_part_nobody_can_work_out_nothing_is_left(record: str | None) -> None:
    access = await _access(_Org(), _rule(FOR_BO, record))

    assert (_left(access, ANA), _left(access, BO)) == (ALL, set()), "only whom the rule concerns"
    assert access.unclear == {"Own_tasks"}


@pytest.mark.parametrize("user", [
    "$User.Department = 'Sales;East'", f"$User.UserRoleId = '{WEST},West'", f"$User.UserRoleId = '{WEST}' OR $User.IsActive = true",
    "$Permission.See_own = 'true'", "$Permission.See_own = $User.IsActive", "$Permission.See_own", OWN, "true = true", "", None,
    "$User.Quota__c = 0.5", "$User.Secret__c = 'AB1234'", "$User.Nickname__c = 'Bo'", "$User.Team__c = 'South'",
    "$User.Hidden__c = 'x'", "$User.UserRole.Name = 'West'", "$User.Region__c = 'Europe'",
], ids=["a semicolon", "an id and a text", "OR", "a custom permission and a text", "a custom permission and a field",
        "a custom permission alone", "no user field", "no field", "empty", "none", "a percentage", "encrypted", "encrypted at rest",
        "a formula", "not shown to the connected user", "of an object not shown", "the label of a picklist's entry"])
async def test_a_user_part_nobody_can_work_out_concerns_everybody(user: str | None) -> None:
    """Each keeps what the record part leaves them: who owns a task may see it, whomever the rule concerns."""
    access = await _access(_Org(), _rule(user, OWN))

    assert (_left(access, ANA), _left(access, BO)) == ({HERS}, {HIS})
    assert access.unclear == {"Own_tasks"}


async def test_where_the_record_part_cannot_be_worked_out_either_nobody_is_left_a_task() -> None:
    access = await _access(_Org(), _rule("NOT($User.IsActive)", "Subject LIKE 'C%'"))

    assert (_left(access, ANA), _left(access, BO), access.unclear) == (set(), set(), {"Own_tasks"})


class TestACustomPermission:
    """``$Permission.See_own = true``: the other way Salesforce's form offers to say whom a rule concerns."""

    @pytest.mark.parametrize("user", ["$Permission.See_own = true", "TRUE=$permission.SEE_OWN"])
    async def test_concerns_who_holds_it_and_nobody_else(self, user: str) -> None:
        org = _Org()
        nobody = await _access(org, _rule(user, OWN))
        assert (_left(nobody, ANA), _left(nobody, BO), nobody.unclear) == (ALL, ALL, set())

        org.give(ITS_SET)
        org.assign(BO, ITS_SET)
        org.assign(ANA, OTHER_SET)
        access = await _access(org, _rule(user, OWN))
        assert (_left(access, ANA), _left(access, BO), access.unclear) == (ALL, {HIS}, set())

    async def test_that_is_missing_can_be_what_a_rule_asks_for(self) -> None:
        org = _Org()
        org.give(ITS_SET)
        org.assign(BO, ITS_SET)
        access = await _access(org, _rule("$Permission.See_own = false", OWN))

        assert (_left(access, ANA), _left(access, BO), access.unclear) == ({HERS}, ALL, set())

    async def test_given_until_yesterday_is_not_held(self) -> None:
        org = _Org()
        org.give(ITS_SET)
        org.assign(BO, ITS_SET, expired=True)
        org.give(GROUPS_OWN_SET)
        org.assign(ANA, GROUPS_OWN_SET, group=GROUP, expired=True)
        access = await _access(org, _rule("$Permission.See_own = true", OWN))

        assert (_left(access, ANA), _left(access, BO), access.unclear) == (ALL, ALL, set())

    @pytest.mark.parametrize("group", [None, GROUP], ids=["a set", "a group"])
    @pytest.mark.parametrize("holds", ["true", "false"])
    async def test_that_counts_only_in_a_session_is_a_doubt(self, holds: str, group: str | None) -> None:
        """Salesforce goes by whether they have switched it on there, which it does not say. Of a group its own set tells
        that they have to."""
        org = _Org()
        switched_on = GROUPS_OWN_SET if group else ITS_SET
        org.give(switched_on)
        org.assign(BO, switched_on, group=group, in_a_session=True)
        access = await _access(org, _rule(f"$Permission.See_own = {holds}", OWN))

        assert (_left(access, BO), access.unclear) == ({HIS}, {"Own_tasks"})
        assert _left(access, ANA) == (ALL if holds == "true" else {HERS})

    @pytest.mark.parametrize("muted", [False, True])
    async def test_from_a_group_is_held_unless_the_group_mutes_it(self, *, muted: bool) -> None:
        """Salesforce names the group's own set where the group gives the permission, and where it mutes that, the set that
        does, which nobody is assigned."""
        org = _Org()
        org.give(ITS_SET)
        org.give(MUTING_SET if muted else GROUPS_OWN_SET)
        org.assign(BO, GROUPS_OWN_SET, group=GROUP)
        held = await _access(org, _rule("$Permission.See_own = true", OWN))
        assert (_left(held, ANA), _left(held, BO), held.unclear) == (ALL, ALL if muted else {HIS}, set())

        missing = await _access(org, _rule("$Permission.See_own = false", OWN))
        assert (_left(missing, ANA), _left(missing, BO), missing.unclear) == ({HERS}, {HIS} if muted else ALL, set())

    async def test_of_a_package_goes_by_its_full_name(self) -> None:
        org = _Org()
        org.give(ITS_SET)
        org.assign(BO, ITS_SET)
        org.setup["CustomPermission"] = [
            {"Id": SEES_OWN, "DeveloperName": "See_own", "NamespacePrefix": "acme"},
            {"Id": OTHER_PERMISSION, "DeveloperName": "See_own", "NamespacePrefix": None},
        ]
        packaged = await _access(org, _rule("$Permission.Acme__See_own = true", OWN))
        assert (_left(packaged, ANA), _left(packaged, BO), packaged.unclear) == (ALL, {HIS}, set())

        own = await _access(org, _rule("$Permission.See_own = true", OWN))
        assert (_left(own, ANA), _left(own, BO), own.unclear) == (ALL, ALL, set())

    @pytest.mark.parametrize("permissions", [
        [], [{"Id": SEES_OWN, "DeveloperName": "See_own", "NamespacePrefix": "acme"}],
        [{"Id": one, "DeveloperName": "See_own", "NamespacePrefix": None} for one in (SEES_OWN, OTHER_PERMISSION)],
    ], ids=["none", "one of a package", "two"])
    async def test_salesforce_does_not_name_concerns_everybody(self, permissions: list[dict[str, Any]]) -> None:
        org = _Org()
        org.give(ITS_SET)
        org.setup["CustomPermission"] = permissions
        access = await _access(org, _rule("$Permission.See_own = true", OWN))

        assert (_left(access, ANA), _left(access, BO), access.unclear) == ({HERS}, {HIS}, {"Own_tasks"})

    async def test_nothing_gives_is_believed_where_salesforce_names_what_gives_another(self) -> None:
        """An empty list may be all the connected user is shown."""
        org = _Org()
        org.setup["SetupEntityAccess"] = []
        access = await _access(org, _rule("$Permission.See_own = true", OWN))

        assert (_left(access, ANA), _left(access, BO), access.unclear) == ({HERS}, {HIS}, {"Own_tasks"})

    LISTS = ("CustomPermission", "SetupEntityAccess", "PermissionSetId IN")

    @pytest.mark.parametrize("word", LISTS)
    async def test_the_connected_user_may_not_look_up_concerns_everybody(self, word: str) -> None:
        org = _Org()
        org.give(ITS_SET)
        org.refused = {word: 400}
        access = await _access(org, _rule("$Permission.See_own = true", OWN))
        assert (_left(access, ANA), _left(access, BO), access.unclear) == ({HERS}, {HIS}, {"Own_tasks"})

        org.refused = {word: 503}
        with pytest.raises(SalesforceRequestFailed):
            await _access(org, _rule("$Permission.See_own = true", OWN))

    async def test_is_looked_up_once_and_only_where_a_rule_names_one(self) -> None:
        org = _Org()
        org.give(ITS_SET)
        await _access(org, _rule(FOR_BO, OWN))
        without = len(org.asked)
        assert not [soql for soql in org.asked if any(word in soql for word in self.LISTS)]

        org.asked.clear()
        by_permission = _rule("$Permission.See_own = true", OWN)
        await _access(org, _rule(FOR_BO, OWN), by_permission, by_permission)
        assert len(org.asked) == without + len(self.LISTS)


async def test_who_differs_from_the_rule_in_capitals_alone_stays_bound() -> None:
    """Salesforce let such a person go. That shows more, and it was one field that was tried. Bo's department is "sales". A
    text of 15 characters is no id for that."""
    access = await _access(_Org(), _rule("$User.Department = 'Sales'", OWN))
    assert (_left(access, ANA), _left(access, BO)) == ({HERS}, {HIS})
    assert access.unclear == {"Own_tasks"}

    org = _Org()
    org.users[BO] = {**USERS[BO], "Department": "Marketingeurope"}
    looks_like_an_id = await _access(org, _rule("$User.Department = 'MarketingEurope'", OWN))
    assert (_left(looks_like_an_id, BO), looks_like_an_id.unclear) == ({HIS}, {"Own_tasks"})


@pytest.mark.parametrize("listed", [f"{WEST},{QUEUE}", f"{QUEUE}, {WEST}", f"{QUEUE},{WEST[:15]}"])
async def test_a_list_of_ids_concerns_nobody_not_even_who_is_on_it(listed: str) -> None:
    """So Salesforce answered for a list of people and for one of roles. Bo has one of these roles."""
    access = await _access(_Org(), _rule(f"$User.UserRoleId = '{listed}'", OWN))

    assert (_left(access, ANA), _left(access, BO), access.unclear) == (ALL, ALL, set())


async def test_who_differs_in_capitals_from_what_an_entry_of_a_picklist_stores_stays_bound() -> None:
    access = await _access(_Org(), _rule("$User.Region__c = 'EMEA_1'", OWN))

    assert (_left(access, ANA), _left(access, BO), access.unclear) == (ALL, {HIS}, {"Own_tasks"})


@pytest.mark.parametrize(("record", "where"), [
    ("Code__c = 'Ab'", None), ("Where__c = $User.Department", "SALES"), ("Where__c = 'KÖLN'", "Köln"), ("Where__c = 'New  York'", "New York"),
], ids=["a field that tells them apart", "two fields", "other letters", "blanks"])
async def test_a_task_that_may_differ_from_the_rule_is_hidden(record: str, where: str | None) -> None:
    org = _Org()
    org.tasks[HERS] = {**TASKS[HERS], "Where__c": where}
    access = await _access(org, _rule("$User.IsActive = true", record))

    assert (_left(access, ANA), access.unclear) == (set(), {"Own_tasks"})


async def test_who_has_no_role_sees_the_tasks_of_owners_without_one() -> None:
    org = _Org()
    org.users[ANA], org.tasks[HERS] = {**USERS[ANA], "UserRoleId": None}, {**TASKS[HERS], "Owner": {"UserRoleId": None}}
    by_role = _rule("$User.IsActive = true", "Owner:User.UserRoleId = $User.UserRoleId")

    access = await _access(org, by_role, tasks=[HERS, HIS])
    assert (_left(access, ANA), _left(access, BO), access.unclear) == ({HERS}, {HIS}, set())

    access = await _access(org, by_role)
    assert (_left(access, ANA), _left(access, BO)) == ({HERS}, {HIS})
    assert access.unclear == {"Own_tasks"}, "nor has a queue: whether that is the same is not known"


async def test_ids_that_differ_in_capitals_alone_are_two() -> None:
    org = _Org()
    other = "00e000000000002AAA"      # WEST but for the capital, with the ending of its own
    org.users[BO] = {**USERS[BO], "UserRoleId": other}
    access = await _access(org, _rule(FOR_BO, OWN))

    assert (_left(access, BO), access.unclear) == (ALL, set())


async def test_an_empty_field_is_not_a_value() -> None:
    """Ana has no division, and two of the tasks no place."""
    access = await _access(_Org(), _rule("$User.Division = 'North'", OWN))
    assert (_left(access, ANA), access.unclear) == (ALL, set())

    access = await _access(_Org(), _rule(FOR_BO, "Where__c = 'Bonn'"))
    assert (_left(access, BO), access.unclear) == ({HIS}, set())

    access = await _access(_Org(), _rule("$User.IsActive = true", "Where__c = $User.Division"))
    assert (_left(access, ANA), access.unclear) == (set(), {"Own_tasks"}), "both are empty: of two texts it is not known"


async def test_what_an_empty_lookup_of_a_person_leads_to_may_only_be_hidden_from_the_connected_user() -> None:
    """Ana has no manager."""
    access = await _access(_Org(), _rule("$User.Manager.Department = 'Board'", OWN))
    assert (_left(access, ANA), _left(access, BO), access.unclear) == ({HERS}, {HIS}, {"Own_tasks"})

    org = _Org()
    org.tasks[HIS] = {**TASKS[HIS], "Where__c": "Board"}
    access = await _access(org, _rule("$User.IsActive = true", "Where__c = $User.Manager.Department"))
    assert (_left(access, ANA), _left(access, BO), access.unclear) == (set(), {HIS}, {"Own_tasks"})


@pytest.mark.parametrize("over", [
    {"IsActive": False}, {"EnforcementType": "Scoping"}, {"TargetEntity": "Event"}, {"TargetEntity": "Invoice__c"},
])
async def test_a_rule_that_hides_no_task_changes_nothing(over: dict[str, object]) -> None:
    org = _Org()
    access = await _access(org, _rule("nonsense", "nonsense", **over))

    assert (access.left_to(ANA), access.left_to("somebody"), access.unclear) == (None, None, set())
    assert org.asked == []


async def test_a_kind_of_rule_that_is_new_hides_what_it_may() -> None:
    access = await _access(_Org(), _rule(FOR_BO, OWN, EnforcementType="Something"))

    assert (_left(access, ANA), _left(access, BO), access.unclear) == (ALL, set(), {"Own_tasks"})


async def test_of_two_rules_for_one_person_both_count() -> None:
    access = await _access(_Org(), _rule(FOR_BO, "IsClosed = false"), _rule("$User.IsActive = true", "Subject = 'Call'"))

    assert (_left(access, ANA), _left(access, BO)) == ({HERS}, {HERS})


async def test_who_holds_two_accounts_sees_what_either_is_left() -> None:
    """The same address on both: in PipesHub that is one person."""
    bound = await _access(_Org(), _rule("$User.IsActive = true", OWN))
    assert _left(bound, ANA, BO) == {HERS, HIS}

    one_free = await _access(_Org(), _rule(FOR_BO, OWN))
    assert one_free.left_to(ANA, BO) is None


async def test_who_sees_all_data_is_bound_by_no_rule() -> None:
    org = _Org()
    org.see_all = {BO}
    access = await _access(org, _rule("$User.IsActive = true", OWN))

    assert (_left(access, ANA), access.left_to(BO)) == ({HERS}, None)


async def test_where_salesforce_does_not_say_who_sees_all_data_everybody_is_bound() -> None:
    org = _Org()
    org.see_all, org.refused = {BO}, {"PermissionSetAssignment": 400}
    access = await _access(org, _rule("$User.IsActive = true", OWN))

    assert (_left(access, ANA), _left(access, BO)) == ({HERS}, {HIS})


async def test_while_the_rules_are_not_known_only_who_sees_all_data_is_left_a_task() -> None:
    org = _Org()
    org.see_all = {BO}
    access = TaskAccess(None, org.rows, org.describe)
    await access.read([ANA, BO], sorted(ALL))

    assert (access.left_to(BO), set(access.left_to(ANA)), access.unclear) == (None, set(), set())
    assert len(org.asked) == 1, "who that is, and nothing of the tasks"


@pytest.mark.parametrize(("hidden", "anas", "bos"), [
    ("UserRoleId FROM User", {HIS}, {HIS}), ("IsClosed FROM Task", ALL, set()),
], ids=["user", "task"])
async def test_a_field_salesforce_refuses_leaves_its_part_unknown(hidden: str, anas: set[str], bos: set[str]) -> None:
    org = _Org()
    org.refused = {hidden: 400}
    access = await _access(org, _rule(FOR_BO, "IsClosed = true"))

    assert (_left(access, ANA), _left(access, BO), access.unclear) == (anas, bos, {"Own_tasks"})


@pytest.mark.parametrize("status", [503, None, 401])
@pytest.mark.parametrize("word", ["PermissionSetAssignment", "FROM User ", "FROM Task "])
async def test_an_answer_that_may_pass_is_no_answer(word: str, status: int | None) -> None:
    org = _Org()
    org.refused = {word: status}

    with pytest.raises(SalesforceRequestFailed):
        await _access(org, _rule(FOR_BO, OWN))


@pytest.mark.parametrize(("word", "known"), [("Subject FROM Task ", True), ("PermissionSetAssignment", False)])
async def test_closed_after_such_an_answer_it_leaves_tasks_to_who_is_known_to_see_all_data(word: str, *, known: bool) -> None:
    """The answer to the first of two rules was there."""
    org = _Org()
    org.see_all, org.refused = {BO}, {word: 503}
    rules = task_rules([_rule("$User.IsActive = true", OWN), _rule("$User.IsActive = true", "Subject = 'Call'")])
    access = TaskAccess(rules, org.rows, org.describe)
    with pytest.raises(SalesforceRequestFailed):
        await access.read([ANA, BO], sorted(ALL))
    access.close()

    assert (_left(access, ANA), _left(access, BO)) == (set(), ALL if known else set())


async def test_what_salesforce_does_not_return_is_in_doubt() -> None:
    org = _Org()
    del org.users[ANA], org.tasks[HIS]
    access = await _access(org, _rule(FOR_BO, OWN))

    assert (_left(access, ANA), _left(access, BO)) == (set(), set()), "Ana may be one of them, and the task is not known"
    assert (access.unclear, access.unseen) == (set(), True), "not the rule is at fault"


async def test_a_task_salesforce_does_not_return_asks_for_no_right() -> None:
    """It was deleted for good, or the connected user cannot open it. Then Salesforce does not say either who can."""
    org = _Org()
    del org.tasks[HERS]
    access = await _access(org, _rule("$User.IsActive = true", OWN))

    assert (_left(access, ANA), _left(access, BO)) == (set(), {HIS})
    assert (access.unclear, access.unseen) == (set(), False)


async def test_whoever_and_whatever_was_not_asked_about_is_hidden() -> None:
    access = await _access(_Org(), _rule(FOR_BO, OWN))

    assert access.left_to("005000000000009AAA") == frozenset()
    assert access.left_to(ANA[:15]) == frozenset()
    assert "00T000000000009AAA" not in access.left_to(BO)


async def test_each_value_is_asked_for_once_and_not_per_person() -> None:
    org = _Org()
    people = [f"0050000000{n:05}AAA" for n in range(1000)]
    tasks = [f"00T0000000{n:05}AAA" for n in range(1000)]
    org.users = dict.fromkeys(people, USERS[BO])
    org.tasks = {t: {"OwnerId": people[int(t[10:15])], "IsClosed": False} for t in tasks}
    access = TaskAccess(task_rules([_rule(FOR_BO, OWN), _rule("$User.IsActive = true", OWN)]), org.rows, org.describe)

    await access.read(people, tasks)

    assert [set(access.left_to(p)) for p in people] == [{t} for t in tasks]
    # Who sees all data; of 500 people or tasks at a time their role, their id, their state and the owners.
    assert len(org.asked) == 1 + 4 * 2

    one_for_all = TaskAccess(task_rules([_rule(FOR_BO, "IsClosed = false")]), org.rows, org.describe)
    await one_for_all.read(people, tasks)
    assert set(one_for_all.left_to(people[0])) == set(tasks)
    assert one_for_all.left_to(people[0]) is one_for_all.left_to(people[999]), "held once, not for each person"


@pytest.mark.parametrize("seed", range(5))
@pytest.mark.parametrize(("kind", "record", "values"), [
    ("text", "Where__c = $User.Division", [None, "", "Bonn", "bonn", "BONN ", "Köln", "Koln", "A  B", "a b", "Rom"]),
    ("caseless", "Where__c = 'bonn'", [None, "", "Bonn", "bonn", "BONN ", "Köln", "Rom"]),
    ("id", "WhatId = $User.UserRoleId", [None, EAST, EAST[:15], f" {EAST}", WEST]),
])
async def test_the_tasks_left_are_those_that_certainly_match_one_by_one(
    seed: int, kind: str, record: str, values: list[str | None],
) -> None:
    """``left_to`` looks values up. This compares each person with each task."""
    pick = random.Random(seed)
    org = _Org()
    people = [f"0050000000{n:05}AAA" for n in range(20)]
    tasks = [f"00T0000000{n:05}AAA" for n in range(40)]
    of_person, of_task = {p: pick.choice(values) for p in people}, {t: pick.choice(values) for t in tasks}
    org.users = {p: {"Division": value, "UserRoleId": value, "IsActive": True} for p, value in of_person.items()}
    org.tasks = {t: {"Where__c": value, "WhatId": value} for t, value in of_task.items()}
    access = TaskAccess(task_rules([_rule("$User.IsActive = true", record)]), org.rows, org.describe)

    await access.read(people, tasks)

    wanted = dict.fromkeys(people, "bonn") if kind == "caseless" else of_person
    answers = {(p, t): same(kind, wanted[p], of_task[t], of_task=True) for p in people for t in tasks}
    assert {(p, t) for p in people for t in access.left_to(p)} == {pair for pair, answer in answers.items() if answer}
    assert access.unclear == ({"Own_tasks"} if None in answers.values() else set())


@pytest.mark.parametrize(("kind", "one", "other", "answer"), [
    ("text", "a", "a", True), ("text", "a", "b", False), ("text", "a", "A", None), ("text", "Café", "CAFE", None),
    ("text", "a  b", "a b", None), ("text", None, "a", False), ("text", None, "", None), ("text", None, None, None),
    ("text", EAST, EAST[:15], False), ("text", EAST, EAST.lower(), None),
    ("caseless", "a b", "A B", True), ("caseless", "a", "b", False), ("caseless", "é", "É", None), ("caseless", "a  b", "A B", None),
    ("caseless", None, None, None),
    ("id", EAST, EAST, True), ("id", EAST, EAST[:15], True), ("id", EAST, WEST, False), ("id", EAST[:15], WEST, False),
    ("id", EAST, f" {EAST}", None), ("id", EAST, f" {WEST}", False), ("id", None, EAST, False), ("id", None, None, None),
    ("id", "00E00000000000a", "00E00000000000A", False), ("id", EAST, f"{EAST},{WEST}", False), ("id", None, "", None),
    ("flag", True, True, True), ("flag", True, False, False), ("flag", None, False, None), ("flag", None, True, False),
    ("number", 1, 1.0, True), ("number", 1, 2.5, False), ("number", None, 0, None), ("number", None, 5, False),
])
def test_two_values_are_equal_or_not_or_it_is_not_certain(kind: str, one: object, other: object, answer: bool | None) -> None:
    assert same(kind, one, other) is answer
    assert same(kind, other, one) is answer
    of_two_lookups = kind == "id" and one is other is None
    assert same(kind, one, other, of_task=True) is (True if of_two_lookups else answer)
