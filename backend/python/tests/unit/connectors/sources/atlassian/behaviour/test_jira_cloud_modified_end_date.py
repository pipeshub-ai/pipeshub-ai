"""An issue edited after the end date of the Modified filter leaves PipesHub with the next normal sync.

The search for changes ends at that date, and every edit that takes an issue from its readers (a level, a restricted
comment, a move, another reporter) moves its ``updated`` past it: no search would return it again.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from atlassian_behaviour_fakes import AtlassianApiStub, json_response
from test_jira_cloud_issues_out_of_view import (  # noqa: F401 - api, fresh_notification_memory, clock: fixtures
    ENG,
    EPIC,
    HOUR_MS,
    MOVED,
    OPS,
    STORY,
    Jira,
    api,
    clock,
    fresh_notification_memory,
)
from test_jira_cloud_sync_behaviour import ready_connector

from app.connectors.core.registry.filters import FilterCollection
from tests.support.trash_store import LIVE, TRASH

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx

def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


END = _ms("2024-05-02T00:00:00+00:00")
DAY_MS = 24 * HOUR_MS
_ACCOUNT_ZONE = ZoneInfo("America/New_York")


class DatedJira(Jira):
    """Also answers the bounds on ``updated``, read in the account's timezone."""

    end: int | None = END
    other_filters: dict[str, Any] = {}      # replaced, never changed

    def __init__(self, stub: AtlassianApiStub, clock: dict[str, int]) -> None:  # noqa: F811
        super().__init__(stub)
        self.clock = clock
        clock["ms"] = END + 12 * HOUR_MS
        self.edits_asked_for: list[tuple[str, str]] = []      # project, since when
        self.not_searchable_yet: set[str] = set()      # edits Jira's search does not know so far

    def _within(self, found: dict[str, Any], jql: str) -> bool:
        at = {f: datetime.fromisoformat(found["fields"][f]).astimezone(_ACCOUNT_ZONE).strftime("%Y-%m-%d %H:%M")
              for f in ("updated", "created")}
        return all({">": at[field] > bound, ">=": at[field] >= bound, "<=": at[field] <= bound}[op]
                   for field, op, bound in re.findall(r'(updated|created) (>=?|<=) "([^"]+)"', jql))

    def _search(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["fields"] != ["id"] or "updated >" not in body["jql"]:
            answer = super()._search(request)
            if answer.status_code != 200 or body["fields"] == ["id"]:
                return answer
            return json_response({"isLast": True, "issues": [i for i in answer.json()["issues"] if self._within(i, body["jql"])]})
        key = re.search(r'project = "(\w+)"', body["jql"])[1]
        self.edits_asked_for.append((key, re.search(r'updated > "([^"]+)"', body["jql"])[1]))
        if self.listing_answer is not None:
            return self.listing_answer
        return json_response({"isLast": True, "issues": [
            {"id": n} for n, i in self.issues.items()
            if n not in self.hidden | self.not_searchable_yet and i["fields"]["project"]["key"] == key
            and self._within(i, body["jql"])]})

    async def sync(self) -> None:
        if self.connector is None:
            self.connector, _ = await ready_connector(self.trash.processor, self.trash.provider)
        self.connector.sync_filters = FilterCollection.from_dict(self.other_filters or ({} if self.end is None else {
            "modified": {"operator": "is_before", "type": "datetime", "value": {"start": None, "end": self.end}}}))
        await super().sync()

    def edit(self, num: int) -> None:
        """Someone edits it, and an hour passes."""
        self.issues[str(num)]["fields"]["updated"] = MOVED
        self.clock["ms"] = _ms(MOVED) + HOUR_MS


@pytest.fixture
def jira(api: AtlassianApiStub, clock: dict[str, int], fresh_notification_memory: Callable[[], None]) -> DatedJira:  # noqa: F811
    return DatedJira(api, clock)


async def test_it_leaves_with_its_files(jira: DatedJira) -> None:
    jira.add(1)
    jira.add(2, files=("900",))
    await jira.sync()
    assert jira.where(1, 2, "attachment_900") == [LIVE] * 3

    jira.edit(2)
    await jira.sync()

    assert jira.where(1, 2, "attachment_900") == [LIVE, None, None]


async def test_a_story_inside_the_filter_keeps_a_stub_of_its_epic_as_after_a_full_sync(jira: DatedJira) -> None:
    jira.add(1, kind=EPIC)
    jira.add(2, parent=1, kind=STORY)
    jira.add(3, parent=2)
    await jira.sync()

    jira.edit(1)
    await jira.sync()

    def placed() -> tuple[object, ...]:
        row = jira.trash.row("1")
        return row["isPlaceholder"], jira.trash.inherits_from("2"), jira.trash.inherits_from("3"), jira.where(1, 2, 3)

    after = placed()
    assert after == (True, {"1"}, {"2"}, [LIVE] * 3)
    await jira.full_sync()
    assert placed() == after


async def test_and_none_below_an_epic_with_a_level_of_its_own(jira: DatedJira) -> None:
    jira.add(1, kind=EPIC)
    jira.add(2, parent=1, kind=STORY)
    await jira.sync()

    jira.put_in_level(1, account_is_in=True)
    jira.edit(1)
    await jira.sync()

    assert jira.where(1, 2) == [None, LIVE]
    assert jira.trash.inherits_from("2") == {ENG[1]}


async def test_moved_to_another_synced_project_it_leaves_too(jira: DatedJira) -> None:
    jira.add(1)
    jira.add(2)
    await jira.sync()

    jira.move(2, OPS)
    jira.edit(2)
    await jira.sync()

    assert jira.where(1, 2) == [LIVE, None]


async def test_let_into_a_level_again_it_stays_away(jira: DatedJira) -> None:
    jira.add(1)
    jira.put_in_level(1, account_is_in=True)
    await jira.sync()
    jira.edit(1)
    jira.put_in_level(1, account_is_in=False)
    await jira.sync()

    jira.put_in_level(1, account_is_in=True)
    for _ in range(3):
        await jira.sync()

    assert jira.where(1) in ([None], [TRASH])


async def test_an_end_date_to_come_changes_nothing_until_it_is_reached(jira: DatedJira) -> None:
    jira.end = _ms(MOVED) + 2 * HOUR_MS
    jira.add(1)
    jira.add(2)
    await jira.sync()
    jira.edit(2)
    await jira.sync()
    assert jira.where(1, 2) == [LIVE, LIVE]
    assert jira.edits_asked_for == []

    jira.clock["ms"] = jira.end + 2 * HOUR_MS
    jira.issues["2"]["fields"]["updated"] = "2024-05-03T12:00:00.000+0000"      # an hour after the end date
    await jira.sync()

    assert jira.where(1, 2) == [LIVE, None]


async def test_a_project_is_asked_only_for_the_edits_since_a_day_before_it_was_last_asked(jira: DatedJira) -> None:
    jira.add(1)
    await jira.sync()
    jira.clock["ms"] += 3 * DAY_MS
    jira.listing_answer = json_response({"errorMessages": ["try later"]}, status=500)
    await jira.sync()
    jira.listing_answer = None
    jira.clock["ms"] += HOUR_MS
    await jira.sync()
    jira.clock["ms"] += HOUR_MS
    await jira.sync()

    # In New York. The day back from the first sync would begin before the end date, and the second got no answer.
    assert [since for key, since in jira.edits_asked_for if key == "ENG"] == ["2024-05-01 20:00"] * 3 + ["2024-05-04 09:00"]


async def test_an_edit_the_search_shows_late_is_found_by_the_next_sync(jira: DatedJira) -> None:
    jira.add(1)
    jira.add(2)
    await jira.sync()
    jira.edit(2)
    jira.not_searchable_yet = {"2"}
    await jira.sync()
    assert jira.where(1, 2) == [LIVE, LIVE]

    jira.not_searchable_yet = set()
    jira.clock["ms"] += HOUR_MS
    await jira.sync()

    assert jira.where(1, 2) == [LIVE, None]


async def test_what_was_edited_just_before_the_end_date_stays(jira: DatedJira) -> None:
    jira.add(1)
    jira.issues["1"]["fields"]["updated"] = "2024-05-01T23:30:00.000+0000"
    jira.clock["ms"] = END + 60_000
    for _ in range(3):
        await jira.sync()
        jira.clock["ms"] += HOUR_MS

    assert jira.where(1) == [LIVE]


async def test_an_edit_listed_again_changes_nothing(jira: DatedJira) -> None:
    jira.add(1, kind=EPIC)
    jira.add(2, parent=1, kind=STORY)
    await jira.sync()
    jira.edit(1)
    await jira.sync()
    stub = jira.trash.row("1")["_key"]
    jira.trash.settle()

    await jira.sync()

    assert (jira.trash.written, jira.trash.events) == ([], [])
    assert jira.trash.row("1")["_key"] == stub


async def test_nothing_goes_when_the_edits_cannot_be_listed(jira: DatedJira) -> None:
    jira.add(1)
    await jira.sync()
    jira.edit(1)
    jira.listing_answer = json_response({"errorMessages": ["try later"]}, status=500)

    await jira.sync()
    assert jira.where(1) == [LIVE]

    jira.listing_answer = None
    await jira.sync()
    assert jira.where(1) == [None]


async def test_without_an_end_date_no_edits_are_asked_for(jira: DatedJira) -> None:
    jira.end = None
    jira.add(1)
    await jira.sync()
    jira.edit(1)
    await jira.sync()

    assert jira.where(1) == [LIVE]
    assert jira.edits_asked_for == []


class TestAParentAFullSyncDoesNotRead:
    """A full sync unlinks what it did not read, and what hangs below it with it. The children are read, and stay."""

    @staticmethod
    def stub(jira: DatedJira, num: int) -> bool:
        return bool((jira.trash.row(str(num)) or {}).get("isPlaceholder"))

    async def tree(self, jira: DatedJira) -> None:
        jira.add(1, kind=EPIC)
        jira.add(2, parent=1, kind=STORY)
        jira.add(3, parent=2)
        await jira.sync()
        assert not self.stub(jira, 1)

    async def test_edited_after_the_end_date(self, jira: DatedJira) -> None:
        await self.tree(jira)

        jira.edit(1)
        jira.edit(2)
        await jira.full_sync()

        assert (self.stub(jira, 1), self.stub(jira, 2), self.stub(jira, 3)) == (False, True, False)
        assert jira.trash.inherits_from("3") == {"2"}

    @pytest.mark.parametrize("filters", [
        {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": END, "end": None}}},
        {"created": {"operator": "is_after", "type": "datetime", "value": {"start": END, "end": None}}},
    ], ids=["modified", "created"])
    async def test_older_than_a_filter_that_was_set_since(self, jira: DatedJira, filters: dict[str, Any]) -> None:
        jira.end = None
        await self.tree(jira)
        for num in (2, 3):
            jira.edit(num)
            jira.issues[str(num)]["fields"]["created"] = MOVED
        jira.other_filters = filters

        for _ in range(2):
            await jira.full_sync()

            assert self.stub(jira, 1)
            assert jira.where(2, 3) == [LIVE, LIVE]
            assert (jira.trash.inherits_from("2"), jira.trash.inherits_from("3")) == ({"1"}, {"2"})

    async def test_archived(self, jira: DatedJira) -> None:
        await self.tree(jira)
        jira.unsearchable = {"1"}

        await jira.full_sync()

        assert self.stub(jira, 1)
        assert jira.trash.inherits_from("2") == {"1"}

    async def test_but_one_that_could_not_be_built_stays_as_it_was(self, jira: DatedJira, monkeypatch: pytest.MonkeyPatch) -> None:
        await self.tree(jira)
        build = jira.connector._build_records_for_issue

        async def fails_for_the_epic(issue: dict[str, Any], *args: object, **kwargs: object) -> object:
            if issue["id"] == "1":
                raise ValueError("unreadable")
            return await build(issue, *args, **kwargs)

        monkeypatch.setattr(jira.connector, "_build_records_for_issue", fails_for_the_epic)
        await jira.full_sync()

        assert jira.where(1) == [LIVE]
        assert not self.stub(jira, 1)

    async def test_children_lost_in_an_earlier_full_sync_come_back_with_the_next_normal_one(self, jira: DatedJira) -> None:
        """The epic was edited after the end date; what stored it since has no place any more."""
        await self.tree(jira)
        jira.edit(1)
        for key in [k for k in jira.trash.graph.sync_points if k.endswith("/issues_past_end_date")]:
            del jira.trash.graph.sync_points[key]

        await jira.sync()

        assert self.stub(jira, 1)
        assert jira.trash.inherits_from("2") == {"1"}
