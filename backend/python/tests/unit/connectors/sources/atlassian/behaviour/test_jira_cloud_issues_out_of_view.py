"""An issue that is no longer in its synced project, for the connector's Jira account, leaves PipesHub on the next sync.

A move to a project the connector does not sync, or a security level that leaves its account out, takes an issue out of
every search the sync makes, and Jira's audit log records neither. Only a comparison of the issue ids shows it. The
connector, its client and the entities processor are real; Jira is a stub that answers as it does for an account that may
not see everything, and the store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import re
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest
from atlassian_behaviour_fakes import AtlassianApiStub, json_response
from atlassian_cloud_fakes import drain_notifications
from test_jira_cloud_sync_behaviour import (  # noqa: F401 - api, fresh_notification_memory: fixtures, used by name
    AUDIT,
    CONNECTOR_ID,
    FREE_PLAN_REFUSAL,
    JIRA,
    SEARCH,
    api,
    fresh_notification_memory,
    issue,
    project,
    ready_connector,
)

from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.atlassian.jira_cloud import connector as jira_cloud
from tests.support.trash_store import LIVE, TRASH, TrashWorld

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx

WRITTEN = "2024-05-01T10:00:00.000+0000"
MOVED = "2024-05-03T09:00:00.000+0000"
HOUR_MS = 60 * 60 * 1000
ENG, OPS, HR = ("ENG", "10000"), ("OPS", "10001"), ("HR", "10002")
INITIATIVE, EPIC, STORY = ("Initiative", 2), ("Epic", 1), ("Story", 0)
NOT_FOUND = json_response(
    {"errorMessages": ["Issue does not exist or you do not have permission to see it."]}, status=404)


class Jira:
    """The issues of a site as Jira shows them to the connector's account: ``hidden`` ones are in no answer."""

    def __init__(self, stub: AtlassianApiStub) -> None:
        self.stub = stub
        self.trash = TrashWorld(CONNECTOR_ID)
        self.synced = [ENG, OPS]                  # HR is left out by the project filter
        self.issues: dict[str, dict[str, Any]] = {}
        self.hidden: set[str] = set()
        self.unsearchable: set[str] = set()       # archived, or just created: the search leaves them out
        self.looked_up: list[list[str]] = []      # the ids of each look-up of stored issues
        self.listing_answer: httpx.Response | None = None      # to all of them
        self.named: list[list[str]] = []          # the ids of each search for issues by id
        self.named_answer: httpx.Response | None = None
        self.levels_answer = json_response({"errorMessages": ["Security level for project does not exist."]}, status=404)
        self.connector = None
        stub.on("GET", AUDIT, {"records": [], "total": 0})      # a paid plan: the log can be read, and names no move
        stub.on("GET", f"{JIRA}/field", json_response([]))
        stub.on("POST", SEARCH, self._search)
        stub.on("POST", f"{JIRA}/issue/bulkfetch", self._bulk)

    def add(self, num: int, where: tuple[str, str] = ENG, *, parent: int | None = None, files: tuple[str, ...] = (),
            kind: tuple[str, int] | None = None) -> None:
        """``kind``: the issue type and its level in the hierarchy. Without one, a task, or below a parent a sub-task."""
        found = issue(num, WRITTEN, project=where[0], attachments=[
            {"id": f, "filename": f"{f}.txt", "mimeType": "text/plain", "size": 12, "created": WRITTEN} for f in files])
        found["fields"].update(project={"id": where[1], "key": where[0]}, security=None)
        if parent is not None:
            found["fields"]["parent"] = {"id": str(parent), "key": self.issues[str(parent)]["key"]}
            kind = kind or ("Sub-task", -1)
        if kind is not None:
            found["fields"]["issuetype"] = {"name": kind[0], "subtask": kind[1] == -1, "hierarchyLevel": kind[1]}
        self.issues[str(num)] = found
        self.stub.on("GET", f"{JIRA}/issue/{num}", lambda _request, i=str(num): (
            NOT_FOUND if i in self.hidden or i not in self.issues else json_response(self.issues[i])))

    def move(self, num: int, where: tuple[str, str]) -> None:
        """As Jira does it: a new key in the new project, the same id, and a new ``updated``."""
        found = self.issues[str(num)]
        found["key"] = f"{where[0]}-{num}"
        found["fields"].update(project={"id": where[1], "key": where[0]}, updated=MOVED)

    def _search(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        jql = body["jql"]
        key = re.search(r'project = "(\w+)"', jql)[1]
        found = [i for n, i in self.issues.items()
                 if n not in self.hidden | self.unsearchable and i["fields"]["project"]["key"] == key]
        if named := re.search(r"(?<!parent )\bid in \(([\d, ]+)\)", jql):
            self.named.append(named[1].split(", "))
            if self.named_answer is not None:
                return self.named_answer
            found = [i for i in found if i["id"] in self.named[-1]]
        elif below := re.search(r"parent in \(([\d, ]+)\)", jql):
            found = [i for i in found if (i["fields"].get("parent") or {}).get("id") in below[1].split(", ")]
        elif "level " in jql:
            found = [i for i in found if i["fields"].get("security")]
        elif "updated >" in jql:
            found = [i for i in found if i["fields"]["updated"] == MOVED]
        return json_response({"issues": found, "isLast": True})

    def delete(self, num: int) -> None:
        """As seen on a real site: the audit log names it, and its stories lose their parent but keep their ``updated``."""
        gone = self.issues.pop(str(num))
        for other in self.issues.values():
            if (other["fields"].get("parent") or {}).get("id") == str(num):
                del other["fields"]["parent"]
        self.stub.on("GET", AUDIT, {"total": 1, "records": [
            {"objectItem": {"typeName": "ISSUE_DELETE", "name": gone["key"]}, "created": MOVED}]})

    def _bulk(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked = body["issueIdsOrKeys"]
        if body["fields"] == ["project"]:
            self.looked_up.append(asked)
            if self.listing_answer is not None:
                return self.listing_answer
        return json_response({"issueErrors": [], "issues": [
            self.issues[i] for i in asked if i in self.issues and i not in self.hidden]})

    def put_in_level(self, *nums: int, account_is_in: bool) -> None:
        """The issues are in the level Staff, which holds a person and, or not, the connector's account."""
        for num in nums:
            self.issues[str(num)]["fields"]["security"] = {"id": "20", "name": "Staff"}
        self.hidden = set() if account_is_in else {str(num) for num in nums}
        self.levels_answer = {"id": 1, "levels": [{"id": "20", "name": "Staff"}]}
        members = ["acc-ana", "acc-connector"] if account_is_in else ["acc-ana"]
        self.stub.on("GET", f"{JIRA}/issuesecurityschemes/level/member", {"isLast": True, "values": [
            {"id": member, "issueSecurityLevelId": "20", "holder": {
                "type": "user", "parameter": member, "user": {"accountId": member}}} for member in members]})

    async def full_sync(self) -> None:
        """A full sync clears every checkpoint of the connector first."""
        self.trash.graph.sync_points.clear()
        await self.sync()

    async def sync(self) -> None:
        """The steps of a run that read issues and find what left."""
        if self.connector is None:
            self.connector, _ = await ready_connector(self.trash.processor, self.trash.provider)
        for key, _ in self.synced:
            self.stub.on("GET", f"{JIRA}/project/{key}/issuesecuritylevelscheme", self.levels_answer)
        listed = [project(key, project_id) for key, project_id in self.synced]
        await self.trash.processor.on_new_record_groups(listed)
        self.connector._scheme_members = {}
        # The run has read the permission schemes by now: nobody browses a project as reporter or assignee only.
        self.connector._browse_issue_holders = {key: [] for key, _ in self.synced}
        await self.connector._sync_all_project_issues(listed, [], None)
        groups = [group for group, _ in listed]
        await self.connector._handle_issue_deletions(None, groups)
        await self.connector._file_parted_issues(groups, [])

    def where(self, *external_ids: int | str) -> list[str | None]:
        return [self.trash.where(str(i)) for i in external_ids]


@pytest.fixture
def jira(api: AtlassianApiStub, fresh_notification_memory: Callable[[], None]) -> Jira:  # noqa: F811
    return Jira(api)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    now = {"ms": 1_800_000_000_000}
    monkeypatch.setattr(jira_cloud, "get_epoch_timestamp_in_ms", lambda: now["ms"])
    return now


@pytest.fixture(params=["log read", "free plan", "no right to the log"])
def audit_log(request: pytest.FixtureRequest, jira: Jira) -> str:
    """Whether Jira lets the account read the audit log. What left is found the same way with it and without."""
    refusal = {"errorMessages": ["You do not have permission to view the audit log."], "errors": {}}
    if request.param != "log read":
        jira.stub.on("GET", AUDIT, json_response(
            FREE_PLAN_REFUSAL if request.param == "free plan" else refusal, status=403))
    return request.param


class TestAnIssueThatLeftItsSyncedProject:
    async def test_moved_out_of_the_sync_it_goes_with_its_sub_task_and_files(self, jira: Jira, audit_log: str) -> None:
        jira.add(1)
        jira.add(2, files=("900",))
        jira.add(3, parent=2)
        await jira.sync()
        assert jira.where(1, 2, 3, "attachment_900") == [LIVE] * 4

        jira.move(2, HR)
        jira.move(3, HR)
        await jira.sync()

        assert jira.where(1, 2, 3, "attachment_900") == [LIVE, TRASH, TRASH, TRASH]

    async def test_hidden_from_the_account_it_goes_too(self, jira: Jira, audit_log: str) -> None:
        jira.add(1)
        jira.add(2, files=("900",))
        await jira.sync()

        jira.hidden.add("2")      # its new security level leaves the connector's account out
        await jira.sync()

        assert jira.where(1, 2, "attachment_900") == [LIVE, TRASH, TRASH]
        assert len(jira.stub.calls("GET", AUDIT)) == 2, "the audit log was asked by both syncs, and named nothing"

    async def test_moved_to_another_synced_project_and_deleted_there_before_the_next_sync(self, jira: Jira) -> None:
        """The audit log names the issue by the key it had last, which PipesHub never stored."""
        jira.add(1)
        jira.add(2)
        await jira.sync()

        jira.move(2, OPS)
        del jira.issues["2"]
        jira.stub.on("GET", AUDIT, {"total": 1, "records": [
            {"objectItem": {"typeName": "ISSUE_DELETE", "name": "OPS-2"}, "created": MOVED}]})
        await jira.sync()

        assert jira.where(1, 2) == [LIVE, TRASH]

    @pytest.mark.parametrize("projects_in_order", [[ENG, OPS], [OPS, ENG]])
    async def test_moved_to_another_synced_project_it_stays_and_is_filed_there(
        self, jira: Jira, projects_in_order: list[tuple[str, str]],
    ) -> None:
        jira.synced = projects_in_order
        jira.add(1)
        jira.add(2)
        jira.add(4, OPS)
        await jira.sync()

        jira.move(2, OPS)
        await jira.sync()

        assert jira.where(1, 2, 4) == [LIVE] * 3
        assert jira.trash.row("2")["externalGroupId"] == OPS[1]
        await jira.sync()
        assert jira.where(2) == [LIVE], "and it stays"

    async def test_a_new_or_archived_issue_the_search_leaves_out_stays_at_one_request_for_all(self, jira: Jira) -> None:
        for num in range(1, 41):
            jira.add(num)
        await jira.sync()

        jira.unsearchable = {str(num) for num in range(1, 41)}
        await jira.sync()

        assert set(jira.where(*range(1, 41))) == {LIVE}
        assert not [r for r in jira.stub.requests if re.search(r"/issue/\d+$", r.url.path)], "not one request each"


class TestAnIssueThatIsBack:
    async def test_shown_to_the_account_again_it_is_read_again(self, jira: Jira) -> None:
        """Nothing about the issue changed, so no search for changes returns it."""
        jira.add(1)
        jira.add(2, files=("900",))
        await jira.sync()
        jira.trash.grant("2", "left@example.com")
        jira.hidden.add("2")
        await jira.sync()
        assert jira.where(2, "attachment_900") == [TRASH, TRASH]

        jira.hidden.clear()
        await jira.sync()
        await jira.sync()

        assert jira.where(1, 2, "attachment_900") == [LIVE] * 3
        assert jira.trash.readers("2") == set(), "without the grants it had"

    async def test_shown_again_while_its_level_cannot_be_read_it_comes_back_to_nobody(self, jira: Jira) -> None:
        jira.add(1)
        jira.add(2)
        await jira.sync()
        jira.trash.grant("2", "left@example.com")
        jira.hidden.add("2")
        await jira.sync()

        jira.hidden.clear()
        jira.levels_answer = json_response({"errorMessages": ["Service Unavailable"]}, status=503)
        jira.issues["2"]["fields"]["security"] = {"id": "20", "name": "Staff"}
        await jira.sync()
        await jira.sync()

        assert jira.where(2) == [LIVE]
        assert (jira.trash.row("2")["accessRule"], jira.trash.readers("2")) == ("RESTRICTED", set())

    async def test_also_when_a_full_sync_ran_while_it_was_hidden(self, jira: Jira) -> None:
        """That clears what the connector remembers of it. Who its level holds is read by every sync."""
        jira.add(1)
        jira.add(2, files=("900",), kind=EPIC)
        jira.add(3, parent=2, kind=STORY)
        jira.put_in_level(2, 3, account_is_in=True)
        await jira.sync()
        jira.trash.grant("2", "left@example.com")
        jira.put_in_level(2, 3, account_is_in=False)
        await jira.sync()
        assert jira.where(1, 2, 3, "attachment_900") == [LIVE, TRASH, TRASH, TRASH]
        await jira.full_sync()

        jira.put_in_level(2, 3, account_is_in=True)
        await jira.sync()

        assert jira.where(1, 2, 3, "attachment_900") == [LIVE] * 4
        assert "left@example.com" not in jira.trash.readers("2")
        assert jira.trash.children("2") == ["3", "attachment_900"], "and its story hangs below it again"

    async def test_also_when_a_sub_task_left_a_stub_in_its_place(self, jira: Jira) -> None:
        jira.add(1)
        jira.add(2, parent=1)
        jira.put_in_level(1, account_is_in=True)
        await jira.sync()
        jira.put_in_level(1, account_is_in=False)
        await jira.full_sync()
        await jira.full_sync()
        assert jira.where(2) == [LIVE]

        jira.put_in_level(1, account_is_in=True)
        await jira.sync()

        assert jira.where(1, 2) == [LIVE, LIVE]
        assert not jira.trash.row("1").get("isPlaceholder")

    async def test_but_not_one_the_date_filters_leave_out(self, jira: Jira) -> None:
        """The pass over a level whose members changed asks Jira for its issues of any date."""
        jira.add(1)
        jira.add(2)
        jira.put_in_level(2, account_is_in=True)
        await jira.sync()
        jira.put_in_level(2, account_is_in=False)
        await jira.sync()
        await jira.full_sync()
        written = jira.connector._parse_jira_timestamp(WRITTEN)
        jira.connector.sync_filters = FilterCollection.from_dict({
            "modified": {"operator": "is_after", "value": {"start": written + HOUR_MS, "end": None}, "type": "datetime"}})

        jira.put_in_level(2, account_is_in=True)
        await jira.sync()

        assert jira.where(1, 2) == [LIVE, TRASH]

    async def test_also_when_every_issue_of_its_project_was_hidden(self, jira: Jira) -> None:
        jira.add(1)
        await jira.sync()
        jira.hidden.add("1")
        await jira.sync()

        jira.hidden.clear()
        await jira.sync()
        await jira.sync()

        assert jira.where(1) == [LIVE]

    async def test_moved_back_into_the_sync_it_returns_without_the_grants_it_had(self, jira: Jira) -> None:
        jira.add(1)
        jira.add(2)
        await jira.sync()
        jira.trash.grant("2", "left@example.com")
        jira.move(2, HR)
        await jira.sync()
        assert jira.where(2) == [TRASH]

        jira.move(2, OPS)
        await jira.sync()

        assert jira.where(2) == [LIVE]
        assert jira.trash.row("2")["externalGroupId"] == OPS[1]
        assert jira.trash.readers("2") == set()


class TestWhatHangsBelowAnIssueThatLeft:
    """It has its place and its readers through that issue, and Jira changes nothing about it, so no search for changes
    returns it."""

    @pytest.fixture(params=["deleted", "hidden", "moved out"])
    def leave(self, request: pytest.FixtureRequest, jira: Jira) -> Callable[[int], None]:
        ways = {"deleted": jira.delete, "hidden": lambda num: jira.hidden.add(str(num)), "moved out": lambda num: jira.move(num, HR)}
        return ways[request.param]

    @staticmethod
    def placed(jira: Jira, num: int) -> tuple[str | None, set[str]]:
        """The issue it is filed under, and what it takes its access from."""
        return jira.trash.row(str(num)).get("externalParentId"), jira.trash.inherits_from(str(num))

    async def test_the_same_sync_files_it_under_its_project(self, jira: Jira, leave: Callable[[int], None]) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY, files=("900",))
        jira.add(3, parent=2)
        jira.add(4, parent=1, kind=STORY)
        await jira.sync()
        assert self.placed(jira, 2) == self.placed(jira, 4) == ("1", {"1"})

        leave(1)
        await jira.sync()

        assert jira.where(1, 2, 3, 4, "attachment_900") == [TRASH, LIVE, LIVE, LIVE, LIVE]
        assert self.placed(jira, 2) == self.placed(jira, 4) == (None, {ENG[1]})
        assert self.placed(jira, 3) == ("2", {"2"}), "a sub-task stays below its story"
        assert jira.named == [["2", "4"]]

    async def test_it_does_not_move_up_to_what_that_issue_hung_under(self, jira: Jira, leave: Callable[[int], None]) -> None:
        jira.add(1, kind=INITIATIVE)
        jira.add(2, parent=1, kind=EPIC)
        jira.add(3, parent=2, kind=STORY)
        await jira.sync()
        assert self.placed(jira, 2) == ("1", {"1"})

        leave(2)
        await jira.sync()

        assert self.placed(jira, 3) == (None, {ENG[1]})

    async def test_it_keeps_readers_while_jira_cannot_be_asked_and_the_next_sync_reads_it(
        self, jira: Jira, leave: Callable[[int], None],
    ) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        await jira.sync()
        leave(1)
        jira.named_answer = json_response({"errorMessages": ["try later"]}, status=500)

        await jira.sync()
        assert jira.where(1, 2) == [TRASH, LIVE]
        assert self.placed(jira, 2) == (None, {ENG[1]})

        jira.named_answer = None
        jira.named.clear()
        await jira.sync()
        await jira.sync()
        assert jira.named == [["2"]], "read once more, and then settled"

    async def test_in_a_project_this_run_did_not_read_it_waits_for_the_next_sync(self, jira: Jira) -> None:
        """Its levels are not known, and it would be written as an open issue."""
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        await jira.sync()
        jira.connector._parted = {"2": ENG[1]}

        await jira.connector._file_parted_issues([], [])
        assert jira.named == []

        await jira.sync()
        assert jira.named == [["2"]]

    async def test_hundreds_are_read_fifty_at_a_time(self, jira: Jira) -> None:
        jira.add(1, kind=EPIC)
        for num in range(2, 122):
            jira.add(num, parent=1, kind=STORY)
        await jira.sync()

        jira.hidden.add("1")
        await jira.sync()

        assert [len(ids) for ids in jira.named] == [50, 50, 20]
        assert {str(self.placed(jira, num)) for num in range(2, 122)} == {str((None, {ENG[1]}))}

    async def test_what_an_earlier_version_left_behind_is_found(self, jira: Jira) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        await jira.sync()
        jira.delete(1)
        await jira.trash.processor.on_records_deleted_cascade(
            [jira.trash.row("1")["_key"]], CONNECTOR_ID, cascade_children=False)
        assert self.placed(jira, 2) == ("1", {"1"}), "below a record in the trash, so nobody reads it"

        await jira.sync()

        assert self.placed(jira, 2) == (None, {ENG[1]})

    async def test_below_an_epic_removed_here_that_jira_still_has_it_stays(self, jira: Jira) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        await jira.sync()
        await jira.trash.processor.on_records_deleted_cascade(
            [jira.trash.row("1")["_key"]], CONNECTOR_ID, cascade_children=False)

        await jira.sync()

        assert self.placed(jira, 2) == ("1", {"1"})
        assert jira.named == []

    async def test_a_sub_task_the_account_still_sees_is_filed_under_its_project_too(self, jira: Jira) -> None:
        """A sub-task otherwise stays below its story, whatever is known of that."""
        jira.add(1)
        jira.add(2, parent=1)
        await jira.sync()
        assert self.placed(jira, 2) == ("1", {"1"})

        jira.hidden.add("1")
        for _ in range(3):
            await jira.sync()

        assert jira.where(1, 2) == [TRASH, LIVE]
        assert self.placed(jira, 2) == (None, {ENG[1]})
        assert jira.named == [["2"]], "read once"

    async def test_an_epic_hidden_while_the_sync_runs_is_not_taken_for_readable(self, jira: Jira) -> None:
        """The sync had read it, and edited stories below it, before it went."""
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        await jira.sync()
        jira.issues["2"]["fields"]["updated"] = MOVED

        def hidden_by_the_time_ids_are_compared(request: httpx.Request) -> httpx.Response:
            if json.loads(request.content)["fields"] == ["project"]:
                jira.hidden.add("1")
            return jira._bulk(request)

        jira.stub.on("POST", f"{JIRA}/issue/bulkfetch", hidden_by_the_time_ids_are_compared)
        await jira.sync()

        assert jira.where(1, 2) == [TRASH, LIVE]
        assert self.placed(jira, 2) == (None, {ENG[1]})

    async def test_below_an_epic_that_moved_to_another_synced_project_it_stays(self, jira: Jira) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        await jira.sync()

        jira.move(1, OPS)
        await jira.sync()
        await jira.sync()

        assert jira.where(1, 2) == [LIVE, LIVE]
        assert self.placed(jira, 2) == ("1", {ENG[1]}), "listed below it, and read by its own project"
        assert jira.named == []

    @pytest.mark.parametrize("status", [429, 500])
    async def test_one_jira_gives_no_answer_for_is_not_opened_to_the_project(self, jira: Jira, status: int) -> None:
        """When the sub-task was read Jira had not copied the level to it yet, so only its story restricts it."""
        jira.add(1)
        jira.add(2, parent=1)
        jira.put_in_level(1, account_is_in=True)
        await jira.sync()
        assert self.placed(jira, 2) == ("1", {"1"})

        jira.put_in_level(1, 2, account_is_in=False)
        jira.stub.on("GET", f"{JIRA}/issue/2", json_response({"errorMessages": ["try later"]}, status=status))
        await jira.sync()

        assert jira.where(2) == [LIVE]
        assert self.placed(jira, 2) == ("1", {"1"})

    async def test_what_leaves_with_it_gets_no_place_in_between(self, jira: Jira, monkeypatch: pytest.MonkeyPatch) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        jira.add(3, parent=2)
        await jira.sync()
        monkeypatch.setattr(jira.trash.processor, "on_records_detached_from_parent", None)

        jira.hidden = {"1", "2", "3"}
        await jira.sync()

        assert jira.where(1, 2, 3) == [TRASH] * 3
        assert jira.named == []

    async def test_it_hangs_below_the_issue_again_once_that_is_back(self, jira: Jira) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        await jira.sync()
        jira.hidden.add("1")
        await jira.sync()
        assert self.placed(jira, 2) == (None, {ENG[1]})

        jira.hidden.clear()
        await jira.sync()
        await jira.sync()

        assert jira.where(1, 2) == [LIVE, LIVE]
        assert self.placed(jira, 2) == ("1", {"1"})


class TestNothingIsRemovedOnAnAnswerThatMayPass:
    @pytest.mark.parametrize("myself", [
        pytest.param(json_response({"message": "Client must be authenticated"}, status=401), id="signed-out"),
        pytest.param(json_response({"message": "try later"}, status=500), id="unknown"),
    ])
    async def test_while_jira_does_not_confirm_the_account(self, jira: Jira, myself: httpx.Response) -> None:
        """Jira answers a revoked token as a visitor, to whom every restricted issue looks gone."""
        jira.add(1)
        jira.add(2)
        await jira.sync()
        jira.hidden = {"1", "2"}
        jira.stub.on("GET", f"{JIRA}/myself", myself)

        await jira.sync()

        assert jira.where(1, 2) == [LIVE, LIVE]

    @pytest.mark.parametrize("status", [400, 429, 500, 503])
    async def test_when_the_look_up_of_all_or_of_the_missing_one_fails(
        self, jira: Jira, status: int, clock: dict[str, int],
    ) -> None:
        jira.add(1)
        jira.add(2)
        await jira.sync()
        failure = json_response({"errorMessages": ["no"]}, status=status)
        jira.move(2, HR)

        jira.listing_answer = failure
        clock["ms"] += HOUR_MS
        await jira.sync()
        assert jira.where(1, 2) == [LIVE, LIVE]

        jira.listing_answer = None
        jira.hidden.add("2")
        jira.stub.on("GET", f"{JIRA}/issue/2", failure)
        clock["ms"] += HOUR_MS
        await jira.sync()
        assert jira.where(1, 2) == [LIVE, LIVE]

        jira.hidden.clear()
        clock["ms"] += HOUR_MS
        await jira.sync()
        assert jira.where(1, 2) == [LIVE, TRASH], "the next sync that can ask finds it"


class TestALargeSite:
    """An OAuth app has a quota of points an hour, so a site larger than ``OWN_READS_PER_HOUR`` is compared in parts."""

    @pytest.fixture(autouse=True)
    def _five_ids_an_hour(self, monkeypatch: pytest.MonkeyPatch, jira: Jira) -> None:
        monkeypatch.setitem(jira_cloud.OWN_READS_PER_HOUR, "compared", 5)

    @staticmethod
    async def _hourly(jira: Jira, clock: dict[str, int], syncs: int) -> list[list[str]]:
        """The projects each of so many hourly syncs compared."""
        names = {project_id: key for key, project_id in jira.synced}
        compared = []
        for _ in range(syncs):
            jira.looked_up.clear()
            await jira.sync()
            stored = [jira.trash.row(i) for ids in jira.looked_up for i in ids if jira.where(i) == [LIVE]]
            compared.append(list(dict.fromkeys(names[row["externalGroupId"]] for row in stored)))
            clock["ms"] += HOUR_MS
        return compared

    async def test_every_project_gets_its_turn(self, jira: Jira, clock: dict[str, int]) -> None:
        jira.synced = [(f"P{n}", f"2000{n}") for n in range(4)]
        for num in range(12):
            jira.add(num + 1, jira.synced[num % 4])

        compared = await self._hourly(jira, clock, 6)

        assert compared[:2] == [["P0", "P1"], ["P2", "P3"]], "those compared longest ago come first"
        assert max(len(c) * 3 for c in compared) < 5 + 3, "and no more than the hourly number and one page"
        jira.move(12, HR)      # in P3
        await self._hourly(jira, clock, 3)
        assert jira.where(12) == [TRASH]

    async def test_the_number_holds_for_all_syncs_of_the_hour(self, jira: Jira, clock: dict[str, int]) -> None:
        for num in range(1, 7):
            jira.add(num)
        await self._hourly(jira, clock, 1)
        clock["ms"] -= clock["ms"] % HOUR_MS
        jira.looked_up.clear()

        for _ in range(4):
            await jira.sync()
            clock["ms"] += HOUR_MS // 4
        assert len(jira.looked_up) == 1

        await jira.sync()
        assert len(jira.looked_up) == 2

    async def test_a_refusal_for_too_many_requests_ends_the_pass_and_the_next_goes_on(
        self, jira: Jira, clock: dict[str, int],
    ) -> None:
        for num, where in enumerate((ENG, OPS), start=1):
            jira.add(num, where)
        jira.listing_answer = json_response({"errorMessages": ["Rate limit exceeded."]}, status=429)

        (first,) = await self._hourly(jira, clock, 1)
        jira.listing_answer = None
        (second,) = await self._hourly(jira, clock, 1)

        assert set(first) == {"ENG"}, "no other project is asked for into the refusal"
        assert second == ["OPS", "ENG"]

    async def test_nor_are_the_issues_removed_earlier(self, jira: Jira, clock: dict[str, int]) -> None:
        jira.add(1)
        jira.add(2)
        await self._hourly(jira, clock, 1)
        jira.hidden.add("2")
        await self._hourly(jira, clock, 1)
        assert jira.where(1, 2) == [LIVE, TRASH]

        jira.listing_answer = json_response({"errorMessages": ["Rate limit exceeded."]}, status=429)
        await self._hourly(jira, clock, 1)

        assert {issue_id for ids in jira.looked_up for issue_id in ids} == {"1"}


class TestAProjectOfManyPages:
    """Our store gives its issues in the order they were first written, four at a time, and five may be asked about in an hour."""

    @pytest.fixture(autouse=True)
    def _pages(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(jira_cloud.OWN_READS_PER_HOUR, "compared", 5)
        monkeypatch.setattr(jira_cloud, "RECORD_SCAN_PAGE_SIZE", 4)
        monkeypatch.setattr(jira_cloud, "uuid4", map("{:08}".format, itertools.count()).__next__)

    @pytest.fixture
    def jira(self, jira: Jira) -> Jira:
        jira.synced = [ENG]
        return jira

    async def test_the_next_sync_goes_on_where_this_one_stopped(self, jira: Jira, clock: dict[str, int]) -> None:
        for num in range(1, 11):
            jira.add(num)
        jira.connector, _ = await ready_connector(jira.trash.processor, jira.trash.provider)

        for _ in range(4):
            await jira.sync()
            clock["ms"] += HOUR_MS

        assert jira.looked_up == [["1", "2", "3", "4"], ["5", "6", "7", "8"], ["9", "10"]] * 2, "a round takes two syncs"

    async def test_no_issue_waits_longer_than_it_takes_to_ask_about_all(self, jira: Jira, clock: dict[str, int]) -> None:
        """Ten small projects use up every hour's five issues, and the large one between them needs three pages."""
        small = [(f"P{n}", f"3000{n}") for n in range(10)]
        jira.synced = [*small[:5], ENG, *small[5:]]
        for num in range(1, 13):
            jira.add(num)
        for num in range(13, 43):
            jira.add(num, small[num % 10])
        asked_at: dict[str, list[int]] = {}
        for hour in range(40):
            jira.looked_up.clear()
            await jira.sync()
            for issue_id in {i for ids in jira.looked_up for i in ids}:
                asked_at.setdefault(issue_id, []).append(hour)
            clock["ms"] += HOUR_MS

        assert len(asked_at) == 42
        waits = [later - before for hours in asked_at.values() for before, later in itertools.pairwise(hours)]
        assert max(waits) <= 9, "42 issues, five in an hour"

    @pytest.mark.parametrize("stopped", [False, True], ids=["Jira takes no more", "the sync is stopped"])
    async def test_a_page_without_an_answer_is_asked_about_again(self, jira: Jira, clock: dict[str, int], stopped: bool) -> None:
        def stop(_request: httpx.Request) -> httpx.Response:
            raise asyncio.CancelledError

        for num in range(1, 7):
            jira.add(num)
        await jira.sync()
        clock["ms"] += 2 * HOUR_MS
        jira.hidden = {"2", "6"}
        jira.stub.on("POST", f"{JIRA}/issue/bulkfetch", [jira._bulk, stop if stopped else json_response({}, status=429)])

        with pytest.raises(asyncio.CancelledError) if stopped else contextlib.nullcontext():
            await jira.sync()
        assert jira.where(2, 6) == [TRASH, LIVE]

        jira.stub.on("POST", f"{JIRA}/issue/bulkfetch", jira._bulk)
        jira.looked_up.clear()
        clock["ms"] += 2 * HOUR_MS
        await jira.sync()
        assert jira.where(2, 6) == [TRASH, TRASH]
        assert jira.looked_up[0] == ["5", "6"]

    async def test_what_jira_always_fails_on_holds_up_nothing_else(
        self, jira: Jira, clock: dict[str, int], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A request that names issue 2, and one for the parent an earlier version removed."""
        monkeypatch.setattr(jira_cloud, "PLACEHOLDER_SWEEP_BATCH", 2)
        jira.add(1, kind=EPIC)
        for num in range(2, 11):
            jira.add(num, **({"parent": 1, "kind": STORY} if num == 5 else {}))
        await jira.sync()
        await jira.trash.processor.on_records_deleted_cascade(
            [jira.trash.row("1")["_key"]], CONNECTOR_ID, cascade_children=False)
        jira.stub.on("GET", f"{JIRA}/issue/1", json_response({}, status=500))

        def fails_on_2(request: httpx.Request) -> httpx.Response:
            named = json.loads(request.content)["issueIdsOrKeys"]
            return json_response({}, status=500) if "2" in named else jira._bulk(request)

        jira.stub.on("POST", f"{JIRA}/issue/bulkfetch", fails_on_2)
        jira.hidden = {"2", "3", "6", "10"}
        for _ in range(3):
            clock["ms"] += HOUR_MS
            await jira.sync()

        assert jira.where(2, 3, 6, 10) == [LIVE, TRASH, TRASH, TRASH], "3 was in one request with 2"
        assert jira.where(4, 5, 7, 8, 9) == [LIVE] * 5
        assert jira.trash.row("5")["externalParentId"] == "1", "nothing is known of its parent"
        await drain_notifications(jira.connector)
        notices = jira.connector._notification_service.sent
        assert "was not complete" in notices[-1]["message"]

        jira.stub.on("POST", f"{JIRA}/issue/bulkfetch", jira._bulk)
        told = len(notices)
        for _ in range(2):
            clock["ms"] += HOUR_MS
            await jira.sync()
        await drain_notifications(jira.connector)
        assert jira.where(2) == [TRASH]
        assert len(jira.connector._notification_service.sent) == told

    @pytest.mark.parametrize(("status", "requests"), [(500, 3), (401, 1), (403, 1), (429, 1), (503, 1)])
    async def test_when_jira_answers_none_the_pass_ends_and_keeps_its_place(
        self, jira: Jira, clock: dict[str, int], monkeypatch: pytest.MonkeyPatch, status: int, requests: int,
    ) -> None:
        monkeypatch.setattr(jira_cloud, "PLACEHOLDER_SWEEP_BATCH", 4)
        jira.synced = [ENG, OPS]
        for num in range(1, 9):
            jira.add(num, ENG if num < 7 else OPS)
        await jira.sync()
        clock["ms"] += HOUR_MS
        jira.hidden = {"1", "7"}
        jira.looked_up.clear()
        jira.listing_answer = json_response({"errorMessages": ["no"]}, status=status)

        await jira.sync()

        assert jira.where(1, 7) == [LIVE, LIVE]
        asked = [tuple(ids) for ids in jira.looked_up]
        assert len(set(asked)) <= requests + 2, "the pages behind are not asked for as well"
        assert len({i for ids in asked for i in ids}) <= 4
        await drain_notifications(jira.connector)
        assert "was not complete" in jira.connector._notification_service.sent[-1]["message"]

        jira.listing_answer = None
        jira.looked_up.clear()
        for _ in range(3):
            clock["ms"] += HOUR_MS
            await jira.sync()
        assert jira.where(1, 7) == [TRASH, TRASH]

    async def test_what_hangs_below_it_on_a_page_not_asked_about_yet_stays_closed(self, jira: Jira, clock: dict[str, int]) -> None:
        """Jira had not copied the level to the sub-task when it was read, so only its story restricts it."""
        jira.add(1)
        for num in range(2, 9):
            jira.add(num)
        jira.add(9, parent=1)
        jira.put_in_level(1, account_is_in=True)
        await jira.sync()
        assert jira.trash.inherits_from("9") == {"1"}
        clock["ms"] += 3 * HOUR_MS
        await jira.sync()      # ends the round
        clock["ms"] += 3 * HOUR_MS

        jira.put_in_level(1, 9, account_is_in=False)
        await jira.sync()

        assert jira.where(1, 9) == [TRASH, LIVE]
        assert jira.trash.inherits_from("9") == {"1"}, "not opened to the project"
        clock["ms"] += 3 * HOUR_MS
        await jira.sync()
        assert jira.where(9) == [TRASH]


async def test_of_many_removed_earlier_all_that_are_shown_again_come_back_at_once(
    jira: Jira, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jira_cloud, "PLACEHOLDER_SWEEP_BATCH", 2)
    for num in range(1, 9):
        jira.add(num)
    await jira.sync()
    jira.hidden = {str(num) for num in range(1, 9)}
    await jira.sync()
    assert jira.where(*range(1, 9)) == [TRASH] * 8

    jira.hidden = {"4"}
    for _ in range(2):
        await jira.sync()

    assert jira.where(*range(1, 9)) == [LIVE] * 3 + [TRASH] + [LIVE] * 4


class TestAProjectLargerThanTheHoursQuota:
    """An OAuth app has so many points an hour: one for each request, and one for each issue returned. When they are used
    up Jira refuses it everything until the next hour. All numbers 1:200, and a sync every half an hour."""

    @pytest.fixture
    def refused(self, monkeypatch: pytest.MonkeyPatch, clock: dict[str, int]) -> list[str]:
        monkeypatch.setitem(jira_cloud.OWN_READS_PER_HOUR, "compared", 100)
        monkeypatch.setattr(jira_cloud, "RECORD_SCAN_PAGE_SIZE", 5)
        used: Counter[int] = Counter()
        refused: list[str] = []
        answer = AtlassianApiStub.__call__

        def within_the_quota(stub: AtlassianApiStub, request: httpx.Request) -> httpx.Response:
            hour = clock["ms"] // HOUR_MS
            if used[hour] >= 325:
                refused.append(request.url.path)
                return json_response({"errorMessages": ["Rate limit exceeded."]}, status=429)
            response = answer(stub, request)
            body = response.json() if response.content else {}
            used[hour] += 1 + len(body.get("issues") or [] if isinstance(body, dict) else body)
            return response

        monkeypatch.setattr(AtlassianApiStub, "__call__", within_the_quota)
        return refused

    async def test_every_change_comes_with_the_next_sync_and_what_left_goes(
        self, jira: Jira, clock: dict[str, int], refused: list[str],
    ) -> None:
        for num in range(1, 501):
            jira.add(num)
        for num in range(501, 508):
            jira.add(num, OPS)
        clock["ms"] -= clock["ms"] % HOUR_MS
        for _ in range(2):
            await jira.sync()      # the first one alone needs more than an hour's points
            clock["ms"] += HOUR_MS
        assert set(jira.where(*range(1, 508))) == {LIVE}
        refused.clear()

        jira.hidden = {"250", "507"}
        for hour in range(6):      # 507 issues, a hundred in an hour
            edited = jira.issues[str(501 + hour)]["fields"]
            edited.update(summary=f"edited in hour {hour}", updated=MOVED)
            for _ in range(2):
                await jira.sync()
                clock["ms"] += HOUR_MS // 2
            assert edited["summary"] in jira.trash.row(str(501 + hour))["recordName"]

        assert jira.where(250, 507) == [TRASH, TRASH]
        assert refused == []
