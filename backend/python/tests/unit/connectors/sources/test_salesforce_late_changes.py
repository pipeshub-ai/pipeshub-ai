"""A change that Salesforce shows late is in the text after the next sync, though something younger is in there already.

Salesforce dates a change when its transaction begins and shows it when that has ended. A sync in between is not told of it, and
meanwhile somebody writes something else. Each sync lists the last five minutes before it once more, so the change does come in
a list, but by its date the text has it. The indexer is played too (test_salesforce_hidden_values.py).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.sources.salesforce import late_changes
from app.connectors.sources.salesforce.late_changes import ListedRows
from app.connectors.sources.salesforce.sync_window import CHECKPOINT_OVERLAP_MS
from tests.unit.connectors.sources.test_salesforce_discussions import (
    QUIET_CASE,
    QUIET_DEAL,
)
from tests.unit.connectors.sources.test_salesforce_field_security import CASE
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL
from tests.unit.connectors.sources.test_salesforce_without_chatter import (
    _a_world,
    _World,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.unit.connectors.sources.test_salesforce_discussions import _OrgWithPosts

BOTH = pytest.mark.parametrize("full", [False, True], ids=["normal sync", "full sync"])
KIND = {DEAL: "Opportunity", CASE: "Case"}
# What somebody does, and whether the text says "Late words" then, or no longer what was said before.
LATE: dict[str, tuple[Callable[[_OrgWithPosts, str, str, str, str], object], bool]] = {
    "a post is deleted": (lambda org, _, post, __, at: org.rows["FeedItem"][post].update(IsDeleted=True, SystemModstamp=at), False),
    "a post is edited": (lambda org, _, post, __, at: org.rows["FeedItem"][post].update(Body="Late words", SystemModstamp=at), True),
    "an answer is deleted": (lambda org, _, __, reply, at: org.rows["FeedComment"][reply].update(IsDeleted=True, SystemModstamp=at), False),
    "somebody posts": (lambda org, record, *_, at: org.post(record, "Late words", at=at), True),
    "somebody answers": (lambda org, _, post, __, at: org.reply(post, "Late words", at=at), True),
    "the record is edited": (lambda org, record, *_, at: org.rows[KIND[record]][record].update(
        Description="Late words", LastModifiedDate=at, SystemModstamp=at), True),
}


def _at_once(world: _World) -> None:
    """Everything is worked off, and no time has passed: the next sync is shown the same minutes again."""
    world.settle()
    world.org.hours -= 1


@pytest.fixture
async def indexed(monkeypatch: pytest.MonkeyPatch) -> _World:
    """Everything was read and indexed an hour ago."""
    world = _a_world(monkeypatch)
    await world.sync_and_index()
    world.settle()
    return world


def _said_on(world: _World, record: str) -> tuple[str, str]:
    """The post and the answer that were on the record from the start."""
    [post] = [key for key, row in world.org.rows["FeedItem"].items() if row["Body"] == f"Words on {record}"]
    [reply] = [key for key, row in world.org.rows["FeedComment"].items() if row["FeedItemId"] == post]
    return post, reply


class TestTheNextSync:
    @BOTH
    @pytest.mark.parametrize("record", [DEAL, CASE])
    @pytest.mark.parametrize(("change", "comes"), LATE.values(), ids=LATE)
    async def test_it_finds_what_has_an_older_date_than_the_text(
        self, indexed: _World, record: str, change: Callable[..., object], *, comes: bool, full: bool,
    ) -> None:
        org = indexed.org
        post, reply = _said_on(indexed, record)
        before, sync_reads, late = org.ago(60), org.ago(0), org.ago(120)
        assert late < before < sync_reads
        org.post(record, "Young words", at=before)
        await indexed.sync_and_index()
        assert "Young words" in indexed.found(record)
        indexed.settle()

        change(org, record, post, reply, at=late)
        await (indexed.full_sync() if full else indexed.sync())

        assert indexed.sent_again() == [record]
        await indexed.index()
        assert "Young words" in indexed.found(record)
        if comes:
            assert "Late words" in indexed.found(record)
        else:
            assert f"Answer on {record}" not in indexed.found(record)
        for sync in (indexed.sync, indexed.full_sync):
            _at_once(indexed)
            await sync()
            assert indexed.sent_again() == [], "once"

    @BOTH
    async def test_it_finds_the_second_of_two_changes_in_one_second(self, indexed: _World, *, full: bool) -> None:
        """The sync before came between them."""
        post, _ = _said_on(indexed, DEAL)
        second = indexed.org.ago(50)
        indexed.org.post(DEAL, "Young words", at=second)
        await indexed.sync_and_index()
        indexed.settle()

        indexed.org.rows["FeedItem"][post].update(IsDeleted=True, SystemModstamp=second)
        await (indexed.full_sync() if full else indexed.sync())

        assert indexed.sent_again() == [DEAL]
        await indexed.index()
        assert "Words on" not in indexed.found(DEAL)
        assert "Young words" in indexed.found(DEAL)

    async def test_it_reads_nothing_twice_when_nothing_came_late(self, indexed: _World) -> None:
        """Syncs can follow each other within those minutes."""
        for record in (DEAL, CASE):
            post, _ = _said_on(indexed, record)
            indexed.org.reply(post, "Young words", at=indexed.org.later())
            indexed.org.edit(KIND[record], record, Amount=1.0, LastModifiedDate=indexed.org.later())
        indexed.org.comment(CASE, "Young words", at=indexed.org.later())
        await indexed.sync_and_index()

        for sync in (indexed.sync, indexed.full_sync, indexed.sync):
            _at_once(indexed)
            await sync()
            assert indexed.sent_again() == []

    async def test_the_first_one_after_the_update_finds_it_too(self, indexed: _World) -> None:
        """The version before noted only its checkpoint."""
        indexed.org.post(DEAL, "Young words", at=indexed.org.ago(60))
        late = indexed.org.ago(120)
        await indexed.sync_and_index()
        for name in [name for name in indexed.trash.graph.sync_points if name.endswith("_rows")]:
            del indexed.trash.graph.sync_points[name]
        indexed.settle()

        indexed.org.post(DEAL, "Late words", at=late)
        await indexed.sync_and_index()

        assert "Late words" in indexed.found(DEAL)


class TestASyncThatDoesNotGetToItsNotes:
    """It wrote records, and their texts were made. What it was shown is noted when a step ends."""

    @staticmethod
    async def _stop(world: _World, monkeypatch: pytest.MonkeyPatch, how: type[BaseException]) -> None:
        update = world.connector.records_sync_point.update_sync_point

        async def stop(key: str, data: dict[str, Any]) -> dict[str, Any]:
            if key == "deals_rows":
                raise how("stopped")
            return await update(key, data)

        with monkeypatch.context() as patch:
            patch.setattr(world.connector.records_sync_point, "update_sync_point", stop)
            with pytest.raises(how):
                await world.connector.run_sync()

    HOW = pytest.mark.parametrize("how", [ConnectionError, asyncio.CancelledError], ids=["the store fails", "the service is stopped"])

    @HOW
    async def test_the_next_one_finds_what_came_late(
        self, indexed: _World, monkeypatch: pytest.MonkeyPatch, how: type[BaseException],
    ) -> None:
        late = indexed.org.ago(120)
        indexed.org.post(DEAL, "Young words", at=indexed.org.ago(60))
        await self._stop(indexed, monkeypatch, how)
        await indexed.index()
        assert "Young words" in indexed.found(DEAL)
        indexed.settle()

        indexed.org.post(DEAL, "Late words", at=late)
        await indexed.sync_and_index()

        assert "Late words" in indexed.found(DEAL)

    @HOW
    async def test_the_next_one_does_not_read_all_of_it_again(
        self, indexed: _World, monkeypatch: pytest.MonkeyPatch, how: type[BaseException],
    ) -> None:
        """As after a program that changed every deal: what the sync wrote before it stopped stays done."""
        for deal in (DEAL, QUIET_DEAL):
            indexed.org.edit("Opportunity", deal, Amount=1.0)
        await self._stop(indexed, monkeypatch, how)
        assert indexed.sent_again() == sorted([DEAL, QUIET_DEAL])
        await indexed.index()
        indexed.settle()

        await indexed.sync()

        assert indexed.sent_again() == []
        assert indexed.stored(QUIET_DEAL)["amount"] == 1.0


class TestMoreChangesThanCanBeNoted:
    """Somebody imports a lot. Here one row of each kind can be noted."""

    @pytest.fixture
    async def busy(self, indexed: _World, monkeypatch: pytest.MonkeyPatch) -> _World:
        monkeypatch.setattr(late_changes, "_NOTED_AT_MOST", 1)
        self.before, self.between = indexed.org.ago(120), indexed.org.ago(50)
        indexed.org.post(DEAL, "Young words", at=indexed.org.ago(60))
        indexed.org.post(QUIET_DEAL, "Young words", at=indexed.org.ago(40))
        await indexed.sync_and_index()
        indexed.settle()
        assert len(indexed.point("deals_rows")["rows"]) == 1
        return indexed

    async def test_the_next_sync_still_finds_what_is_younger_than_the_rows_left_out(self, busy: _World) -> None:
        busy.org.post(QUIET_DEAL, "Late words", at=self.between)

        await busy.sync()

        assert busy.sent_again() == [QUIET_DEAL]

    async def test_what_is_older_is_found_by_a_full_sync(self, busy: _World) -> None:
        """Nobody can tell it from what was there before. So that sync reads each text again that can lack something."""
        busy.org.post(DEAL, "Late words", at=self.before)
        for _ in range(2):
            await busy.sync()
            assert busy.sent_again() == []
            busy.settle()

        await busy.full_sync()

        assert busy.sent_again() == sorted([DEAL, QUIET_DEAL]), "and no other"
        await busy.index()
        assert "Late words" in busy.found(DEAL)
        busy.settle()
        await busy.full_sync()
        assert busy.sent_again() == [], "once"

    async def test_a_text_that_was_made_well_after_those_minutes_is_not_read_again(self, busy: _World) -> None:
        busy.org.edit("Opportunity", DEAL, Amount=1.0, LastModifiedDate=busy.org.later())
        await busy.sync_and_index()
        busy.settle()

        await busy.full_sync()

        assert busy.sent_again() == [QUIET_DEAL]


NOW = 1_700_000_000_000
FIVE_MINUTES_AGO = NOW - CHECKPOINT_OVERLAP_MS


def _at(ms: int) -> str:
    """As Salesforce writes a time."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class TestWhatIsNoted:
    def test_the_rows_of_written_records_that_the_next_sync_is_shown_again(self) -> None:
        listed = ListedRows({"006": {}, "500": {}}, NOW)
        listed.add(DEAL, "0D51", _at(NOW - 1_000))
        listed.add(DEAL, "0D52", _at(FIVE_MINUTES_AGO - 1_000))
        listed.add(QUIET_DEAL, "0D53", _at(NOW - 1_000))
        listed.add("00T000000000001AAA", "0D54", _at(NOW - 1_000))
        listed.written(DEAL, _at(NOW - 2_000))
        listed.written(QUIET_CASE, _at(NOW - 3_000))

        deals, cases = (listed.note(kind, all_judged=False) for kind in ("006", "500"))

        assert deals == {"from": FIVE_MINUTES_AGO, "rows": [f"0D51:{NOW - 1_000}", f"{DEAL}:{NOW - 2_000}"], "unsure": None,
                         "keepOnFullSync": True}
        assert cases["rows"] == [f"{QUIET_CASE}:{NOW - 3_000}"]

    def test_a_kind_nobody_ever_read_has_nothing_new(self) -> None:
        """A first import of many records is not noted row by row."""
        listed = ListedRows({"006": {"from": None}}, NOW)
        listed.written(DEAL, _at(NOW - 2_000))

        assert not listed.lacks(DEAL, str(NOW - 2_000))
        assert listed._new == {}

    @pytest.mark.parametrize(("rows", "version", "lacks"), [
        ({}, NOW, False),
        ({"0D51": NOW - 1_000}, NOW - 1_000, False),
        ({"0D51": NOW - 9_000}, NOW - 1_000, True),
        ({"0D51": NOW - 1_000, "0D52": NOW - 1_000}, NOW - 1_000, True),
        ({"0D51": NOW - 1_000, "noted": NOW - 1_000}, NOW - 1_000, True),
        ({"0D51": NOW - 1_000, "noted": NOW - 9_000}, NOW - 1_000, False),
        ({"noted": NOW - 1_000}, NOW - 1_000, False),
        ({"0D51": FIVE_MINUTES_AGO - 1_000}, NOW - 1_000, False),
    ], ids=["no row", "its newest change", "an older one", "two of one time", "one of the time of a noted one", "after a noted one",
            "only a noted one", "before the time that was noted"])
    def test_a_text_can_lack_a_row_that_did_not_give_it_its_date(self, rows: dict[str, int], version: int, *, lacks: bool) -> None:
        noted = [f"noted:{NOW - 1_000}", f"noted:{NOW - 9_000}"]
        listed = ListedRows({"006": {"from": FIVE_MINUTES_AGO, "rows": noted}}, NOW)
        for _ in range(2):      # a list can be read twice in a sync
            for row, at in rows.items():
                listed.add(DEAL, row, _at(at))

        assert listed.lacks(DEAL, str(version)) is lacks

    def test_of_too_many_the_newest_and_from_when_on_they_are_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(late_changes, "_NOTED_AT_MOST", 2)
        listed = ListedRows({"006": {}}, NOW)
        for second in (4, 1, 3, 2):
            listed.add(DEAL, f"0D5{second}", _at(NOW - second * 1_000))
        listed._written.add(DEAL)

        note = listed.note("006", all_judged=False)

        assert note["rows"] == [f"0D51:{NOW - 1_000}", f"0D52:{NOW - 2_000}"]
        assert note["from"] == NOW - 3_000 + 1
        assert note["unsure"] == [FIVE_MINUTES_AGO, FIVE_MINUTES_AGO + 2 * CHECKPOINT_OVERLAP_MS]

    def test_when_something_can_be_missing_is_noted_until_every_text_was_looked_at(self) -> None:
        unsure = [NOW - 9_000_000, NOW - 8_000_000]
        noted = {"006": {"from": FIVE_MINUTES_AGO, "rows": [], "unsure": unsure}}
        listed = ListedRows(noted, NOW)

        assert listed.note("006", all_judged=False)["unsure"] == unsure
        assert listed.note("006", all_judged=True)["unsure"] is None
        assert [listed.may_lack(DEAL, at) for at in (unsure[0] - 1, *unsure, unsure[1] + 1)] == [False, True, True, False]
        assert not listed.may_lack(CASE, unsure[0])

    def test_it_stays_small(self) -> None:
        """The notes of a connector are small rows in the store."""
        listed = ListedRows({"006": {}}, NOW)
        for number in range(20_000):
            listed.add(DEAL, f"0D5{number:012}AAA", _at(NOW - number % 300 * 1_000))
        listed._written.add(DEAL)

        assert len(json.dumps(listed.note("006", all_judged=False))) < 80_000
