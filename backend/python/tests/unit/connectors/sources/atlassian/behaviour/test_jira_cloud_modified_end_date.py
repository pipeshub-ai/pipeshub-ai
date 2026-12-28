"""An issue edited after the end date of the Modified filter leaves PipesHub with the next normal sync.

The search for changes ends at that date, and every edit that takes an issue from its readers (a level, a restricted
comment, a move, another reporter) moves its ``updated`` past it: no search would return it again.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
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

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.atlassian.jira_cloud import connector as jira_cloud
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
        self.breaks_off = False      # a search says that more issues follow, and gives no way to them
        self.edits_per_page = 5000
        self.cut_after: int | None = None      # so many edits, the oldest: an answer that ends there warns that it was cut
        self.pages_until_refused: int | None = None      # of the edits; no page is refused without it
        self.refusal: httpx.Response | BaseException = json_response({"errorMessages": ["try later"]}, status=500)
        self.keeps_to_the_dates = True

    def _within(self, found: dict[str, Any], jql: str) -> bool:
        at = {f: datetime.fromisoformat(found["fields"][f]).astimezone(_ACCOUNT_ZONE).strftime("%Y-%m-%d %H:%M")
              for f in ("updated", "created")}
        return all({">": at[field] > bound, ">=": at[field] >= bound, "<=": at[field] <= bound}[op]
                   for field, op, bound in re.findall(r'(updated|created) (>=?|<=) "([^"]+)"', jql))

    def _search(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["fields"] != ["updated"]:
            answer = super()._search(request)
            if answer.status_code != 200:
                return answer
            return json_response({"isLast": not self.breaks_off,
                                  "issues": [i for i in answer.json()["issues"] if self._within(i, body["jql"])]})
        key = re.search(r'project = "(\w+)"', body["jql"])[1]
        start = int(body.get("nextPageToken") or 0)
        if not start:
            self.edits_asked_for.append((key, re.search(r'updated > "([^"]+)"', body["jql"])[1]))
        if self.listing_answer is not None:
            return self.listing_answer
        if self.pages_until_refused is not None:
            self.pages_until_refused -= 1
            if self.pages_until_refused < 0:
                if isinstance(self.refusal, BaseException):
                    raise self.refusal
                return self.refusal
        assert body["jql"].endswith("ORDER BY updated ASC, id ASC")
        edited = sorted(((i["fields"]["updated"], int(n)) for n, i in self.issues.items()
                         if n not in self.hidden | self.not_searchable_yet and i["fields"]["project"]["key"] == key
                         and (not self.keeps_to_the_dates or self._within(i, body["jql"]))))
        edited = edited[:self.cut_after]
        end = start + self.edits_per_page
        return json_response({
            **({} if self.cut_after is None else {"warnings": ["The search results were truncated."]}),
            "isLast": end >= len(edited), **({"nextPageToken": str(end)} if end < len(edited) else {}),
            "issues": [{"id": str(n), "fields": {"updated": updated}} for updated, n in edited[start:end]]})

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


async def test_what_the_store_fails_to_delete_goes_with_the_next_sync(
    jira: DatedJira, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jira.add(1)
    await jira.sync()
    jira.edit(1)
    jira.clock["ms"] += 2 * DAY_MS      # more than a finished read looks back
    with monkeypatch.context() as failing:
        failing.setattr(jira.trash.processor, "on_records_deleted_cascade", AsyncMock(return_value={"success": False}))
        await jira.sync()
    assert jira.where(1) == [LIVE]

    await jira.sync()

    assert jira.where(1) == [None]


def _edited_in_turn(jira: DatedJira, *nums: int) -> None:
    """Each a minute after the one before, and an hour passes."""
    for minute, num in enumerate(nums):
        jira.edit(num)
        jira.issues[str(num)]["fields"]["updated"] = f"2024-05-03T12:{minute:02}:00.000+0000"


@pytest.mark.parametrize("stopped", [False, True], ids=["Jira refuses a page", "the sync is stopped"])
async def test_a_read_of_the_edits_that_breaks_off_goes_on_from_there(jira: DatedJira, stopped: bool) -> None:
    for num in range(1, 6):
        jira.add(num)
    await jira.sync()
    _edited_in_turn(jira, 1, 2, 3, 4, 5)
    jira.edits_per_page, jira.pages_until_refused = 2, 2
    if stopped:
        jira.refusal = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError) if stopped else contextlib.nullcontext():
        await jira.sync()
    assert jira.where(1, 2, 3, 4, 5) == [None] * 4 + [LIVE]

    jira.pages_until_refused = None
    await jira.sync()
    assert jira.where(5) == [None]
    # In New York: a minute before the edit of the fourth.
    assert [since for key, since in jira.edits_asked_for if key == "ENG"][-1] == "2024-05-03 08:02"


async def test_an_answer_jira_cut_short_is_not_the_last(jira: DatedJira) -> None:
    for num in (1, 2, 3):
        jira.add(num)
    await jira.sync()
    _edited_in_turn(jira, 1, 2, 3)
    jira.clock["ms"] += 2 * DAY_MS      # more than a finished read looks back
    jira.cut_after = 2
    await jira.sync()
    assert jira.where(1, 2, 3) == [None, None, LIVE]

    jira.cut_after = None
    await jira.sync()

    assert jira.where(3) == [None]


async def test_no_more_edits_are_read_within_an_hour_than_the_limit(jira: DatedJira, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(jira_cloud.OWN_READS_PER_HOUR, "late", 4)
    for num in range(1, 7):
        jira.add(num)
    jira.add(10, OPS)
    await jira.sync()
    _edited_in_turn(jira, 10, 1, 2, 3, 4, 5, 6)
    jira.edits_per_page = 2
    await jira.sync()
    assert jira.where(1, 2, 3, 4, 5, 6, 10) == [None] * 4 + [LIVE] * 3

    jira.edits_asked_for.clear()
    await jira.sync()
    assert jira.edits_asked_for == []

    jira.clock["ms"] += HOUR_MS
    await jira.sync()
    assert jira.where(5, 6, 10) == [None] * 3
    assert [key for key, _ in jira.edits_asked_for] == ["OPS", "ENG"], "the project furthest behind first"


async def test_a_bulk_edit_larger_than_the_limit_does_not_hold_it_up(jira: DatedJira, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(jira_cloud.OWN_READS_PER_HOUR, "late", 2)
    for num in range(1, 8):
        jira.add(num)
    await jira.sync()
    for num in range(1, 7):      # all in the same minute
        jira.edit(num)
    _edited_in_turn(jira, 7)
    jira.edits_per_page = 1

    for _ in range(3):
        await jira.sync()
        jira.clock["ms"] += 2 * HOUR_MS

    assert jira.where(1, 2, 3, 4, 5, 6, 7) == [None] * 7


async def test_no_other_project_is_asked_into_a_refusal_for_too_many_requests(jira: DatedJira) -> None:
    jira.add(1)
    jira.add(2, OPS)
    await jira.sync()
    jira.edit(1)
    jira.edit(2)
    jira.edits_asked_for.clear()
    jira.listing_answer = json_response({"errorMessages": ["Rate limit exceeded."]}, status=429)

    await jira.sync()
    assert {key for key, _ in jira.edits_asked_for} == {"ENG"}

    jira.listing_answer = None
    jira.clock["ms"] += HOUR_MS
    await jira.sync()
    assert jira.where(1, 2) == [None, None]


async def test_an_answer_that_does_not_keep_to_the_dates_takes_nothing_inside_the_filter(jira: DatedJira) -> None:
    jira.add(1)
    jira.add(2)
    await jira.sync()
    jira.edit(2)
    jira.keeps_to_the_dates = False

    await jira.sync()

    assert jira.where(1, 2) == [LIVE, None]


async def test_without_an_end_date_no_edits_are_asked_for(jira: DatedJira) -> None:
    jira.end = None
    jira.add(1)
    await jira.sync()
    jira.edit(1)
    await jira.sync()

    assert jira.where(1) == [LIVE]
    assert jira.edits_asked_for == []


CREATED_LATER = {"created": {"operator": "is_after", "type": "datetime", "value": {"start": END, "end": None}}}
MODIFIED_LATER = {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": END, "end": None}}}


class TestAFilterSetLater:
    """Nobody edits anything in Jira. A date filter is set after a first sync, and the full sync it starts reads fewer
    issues; at its end it unlinks each record it did not see. What the filter keeps needs every parent above it."""

    @staticmethod
    def add(jira: DatedJira, num: int, *, new: bool, updated: bool | None = None, **kwargs: object) -> None:
        """``new``: created after the date the filter is set to, and ``updated`` after it, unless told otherwise."""
        jira.add(num, **kwargs)
        fields = jira.issues[str(num)]["fields"]
        if new:
            fields["created"] = MOVED
        if new if updated is None else updated:
            fields["updated"] = MOVED

    @staticmethod
    async def full_sync(jira: DatedJira, filters: dict[str, Any] | None = None) -> set[str]:
        """To its end. Returns the issues it did not see: they lose their place and their readers."""
        jira.end, jira.other_filters = None, filters or {}
        processor, graph = jira.trash.processor, jira.trash.graph
        jira.clock["ms"] = _ms(MOVED) + HOUR_MS
        run = processor.begin_full_sync_run(jira.trash.connector_id)
        try:
            await jira.full_sync()
            await jira.connector._sweep_placeholder_records({ENG[1]}, {ENG[1]})
        finally:
            processor.end_full_sync_run(jira.trash.connector_id, run)
        records = CollectionNames.RECORDS.value
        unseen = [row for row in graph.collections[records].values() if not run.has(records, row["_key"])]
        for row in unseen:
            for collection in (CollectionNames.BELONGS_TO, CollectionNames.INHERIT_PERMISSIONS, CollectionNames.NODE_RELATIONS):
                graph.delete_edges_from(collection.value, row["_key"], records)
                graph.delete_edges_to(collection.value, row["_key"], records)
        return {row["externalRecordId"] for row in unseen}

    @staticmethod
    def above(jira: DatedJira, num: int) -> list[str]:
        """What the issue takes its access from, up to the project."""
        chain: list[str] = []
        at = str(num)
        while at != ENG[1]:
            [at] = jira.trash.inherits_from(at) or {"nobody"}
            chain.append(at)
            if at == "nobody":
                break
        return chain

    async def as_from_the_start(self, jira: DatedJira, filters: dict[str, Any]) -> None:
        """What is stored is what a connector stores that has had this filter from its first sync on."""
        def stored(world: DatedJira) -> dict[str, object]:
            rows = world.trash.graph.collections[CollectionNames.RECORDS.value].values()
            return {i: (bool(world.trash.row(i)["isPlaceholder"]), sorted(world.trash.inherits_from(i)), world.trash.readers(i))
                    for i in sorted(row["externalRecordId"] for row in rows) if world.trash.inherits_from(i)}

        fresh = DatedJira(jira.stub, jira.clock)
        fresh.issues, fresh.hidden, fresh.levels_answer = jira.issues, jira.hidden, jira.levels_answer
        await self.full_sync(fresh, filters)
        assert stored(jira) == stored(fresh)

    @pytest.mark.parametrize(("epic", "story"), [(False, True), (True, False), (False, False)],
                             ids=["the epic", "the story", "both"])
    async def test_a_sub_task_keeps_its_place_whatever_falls_out_above_it(
        self, jira: DatedJira, epic: bool, story: bool,
    ) -> None:
        self.add(jira, 1, new=epic, kind=EPIC)
        self.add(jira, 2, new=story, parent=1, kind=STORY)
        self.add(jira, 3, new=True, parent=2, files=("900",))
        assert await self.full_sync(jira) == set()

        for _ in range(2):
            assert await self.full_sync(jira, CREATED_LATER) == set()
            assert self.above(jira, 3) == ["2", "1", ENG[1]]
            assert [bool(jira.trash.row(i)["isPlaceholder"]) for i in "123"] == [not epic, not story, False]
        assert jira.trash.inherits_from("attachment_900") == {"3"}

        assert await self.full_sync(jira) == set()
        assert self.above(jira, 3) == ["2", "1", ENG[1]]
        assert [bool(jira.trash.row(i)["isPlaceholder"]) for i in "123"] == [False] * 3

    @pytest.mark.parametrize("meanwhile", [
        "nothing", "the epic is hidden", "the epic was in the trash", "the sub-task has a level", "the story moved below another epic"])
    async def test_it_is_as_on_a_connector_that_starts_with_the_filter(self, jira: DatedJira, meanwhile: str) -> None:
        """Two epics; below each a story inside and one outside, each with a sub-task inside and one outside."""
        self.add(jira, 30, new=False, kind=EPIC)
        for epic in (10, 20):
            self.add(jira, epic, new=False, kind=EPIC)
            for story, new in ((epic + 1, True), (epic + 5, False)):
                self.add(jira, story, new=new, parent=epic, kind=STORY)
                self.add(jira, story + 1, new=True, parent=story)
                self.add(jira, story + 2, new=False, parent=story)
        await self.full_sync(jira)
        if meanwhile == "the epic was in the trash":
            jira.hidden.add("10")
            await jira.sync()
            assert jira.where(10) == [TRASH]
            jira.hidden.clear()
        elif meanwhile == "the epic is hidden":
            jira.hidden.add("10")
        elif meanwhile == "the sub-task has a level":
            jira.put_in_level(16, account_is_in=True)
        elif meanwhile == "the story moved below another epic":
            jira.issues["15"]["fields"]["parent"] = {"id": "30", "key": jira.issues["30"]["key"]}

        unseen = await self.full_sync(jira, CREATED_LATER)

        assert unseen & {"11", "12", "16", "21", "22", "26"} == set(), "what the filter keeps"
        assert {"13", "17", "23", "27"} <= unseen, "and what it leaves out"
        await self.as_from_the_start(jira, CREATED_LATER)

    async def test_nothing_goes_when_a_search_breaks_off(self, jira: DatedJira) -> None:
        self.add(jira, 1, new=False, kind=EPIC)
        self.add(jira, 2, new=False, parent=1, kind=STORY)
        self.add(jira, 3, new=True, parent=2)
        await self.full_sync(jira)

        jira.breaks_off = True
        await self.full_sync(jira, CREATED_LATER)

        assert jira.where(1, 2, 3) == [LIVE] * 3
        assert not any(jira.trash.row(i)["isPlaceholder"] for i in "123")

    async def test_a_sub_task_that_cannot_be_read_again_keeps_a_place(self, jira: DatedJira) -> None:
        self.add(jira, 1, new=False, kind=EPIC)
        self.add(jira, 2, new=False, parent=1, kind=STORY)
        self.add(jira, 3, new=True, parent=2)
        await self.full_sync(jira)

        jira.named_answer = json_response({"errorMessages": ["try later"]}, status=500)
        await self.full_sync(jira, CREATED_LATER)
        assert self.above(jira, 3) == [ENG[1]]

        jira.named_answer = None
        await self.full_sync(jira, CREATED_LATER)
        await self.as_from_the_start(jira, CREATED_LATER)

    async def test_an_ancestor_that_cannot_be_looked_up_does_not_cost_the_sub_task_its_place(self, jira: DatedJira) -> None:
        self.add(jira, 1, new=False, updated=True, kind=EPIC)
        self.add(jira, 2, new=False, parent=1, kind=STORY)
        self.add(jira, 3, new=True, parent=2)
        await self.full_sync(jira)
        await self.full_sync(jira, MODIFIED_LATER)      # the story is a stub by now, below the epic
        look_up = jira.connector._bulk_fetch_ancestor_level

        async def fails(frontier: list[object]) -> list[None]:
            jira.connector._ancestor_read_failed = True
            return [None] * len(frontier)

        jira.connector._bulk_fetch_ancestor_level = fails
        await self.full_sync(jira, CREATED_LATER)
        jira.connector._bulk_fetch_ancestor_level = look_up

        assert self.above(jira, 3)[-1] == ENG[1]

    async def test_and_when_both_are_edited_after_an_end_date(self, jira: DatedJira) -> None:
        """No full sync here: the next normal one finds the edits."""
        for num, above in ((1, None), (2, 1), (3, 2), (4, 1), (5, 4)):
            jira.add(num, parent=above, kind=EPIC if above is None else STORY if above == 1 else None)
        await jira.sync()

        jira.edit(1)
        jira.edit(2)
        await jira.sync()
        await jira.connector._sweep_placeholder_records({ENG[1]})

        assert [bool(jira.trash.row(i)["isPlaceholder"]) for i in "12345"] == [True, True, False, False, False]
        assert (self.above(jira, 3), self.above(jira, 5)) == (["2", "1", ENG[1]], ["4", "1", ENG[1]])

    async def test_and_when_the_epic_falls_out_after_the_story(self, jira: DatedJira) -> None:
        self.add(jira, 1, new=False, updated=True, kind=EPIC)
        self.add(jira, 2, new=False, parent=1, kind=STORY)
        self.add(jira, 3, new=True, parent=2)
        await self.full_sync(jira)
        assert await self.full_sync(jira, MODIFIED_LATER) == set()
        assert self.above(jira, 3) == ["2", "1", ENG[1]]

        assert await self.full_sync(jira, CREATED_LATER) == set()

        assert self.above(jira, 3) == ["2", "1", ENG[1]]
        assert jira.trash.row("1")["isPlaceholder"]

    async def test_a_stub_keeps_its_place_when_the_epic_above_it_goes(self, jira: DatedJira) -> None:
        self.add(jira, 1, new=True, kind=EPIC)
        self.add(jira, 2, new=False, parent=1, kind=STORY)
        self.add(jira, 3, new=True, parent=2)
        await self.full_sync(jira, CREATED_LATER)
        assert self.above(jira, 3) == ["2", "1", ENG[1]]

        jira.hidden.add("1")
        await jira.sync()

        assert jira.where(1) == [TRASH]
        assert self.above(jira, 3) == ["2", ENG[1]]

    async def test_a_story_the_filter_leaves_out_too_does_not_stay_with_its_sister(self, jira: DatedJira) -> None:
        self.add(jira, 1, new=False, kind=EPIC)
        self.add(jira, 2, new=True, parent=1, kind=STORY)
        self.add(jira, 3, new=False, parent=1, kind=STORY)
        await self.full_sync(jira)

        assert await self.full_sync(jira, CREATED_LATER) == {"3"}

        assert self.above(jira, 2) == ["1", ENG[1]]
        assert jira.trash.inherits_from("3") == set()

    async def test_what_a_full_sync_took_out_does_not_come_back_when_its_epic_goes(self, jira: DatedJira) -> None:
        self.add(jira, 1, new=True, kind=EPIC)
        self.add(jira, 2, new=True, parent=1, kind=STORY)
        self.add(jira, 3, new=False, parent=1, kind=STORY)
        await self.full_sync(jira)
        assert await self.full_sync(jira, CREATED_LATER) == {"3"}
        self.add(jira, 4, new=True, parent=1, kind=STORY)
        await jira.sync()

        jira.hidden.add("1")      # its new level leaves the connector's account out
        for _ in range(2):
            await jira.sync()

            assert jira.where(1, 2, 4) == [TRASH, LIVE, LIVE]
            assert [jira.trash.inherits_from(i) for i in "234"] == [{ENG[1]}, set(), {ENG[1]}]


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
