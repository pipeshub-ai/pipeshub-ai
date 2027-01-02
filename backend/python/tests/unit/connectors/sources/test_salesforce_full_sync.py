"""A full sync writes every record, and has only those texts made again that say something else than Salesforce has by now.

It has to write them all, since what it did not write is unlinked after it. But each text costs requests to Salesforce, and
indexing. When a record last changed is in the lists a sync reads anyway, and so is when people last said something about it. The
indexer is played too (test_salesforce_hidden_values.py), and the processor notes what the sync wrote, as on the platform.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce import connector
from app.utils.user_errors import INDEXING_STOPPED
from tests.unit.connectors.sources.test_salesforce_discussions import (
    CALL,
    COMMENT_CHANGES,
    POST_CHANGES,
    QUIET_CASE,
    QUIET_DEAL,
    _OrgWithPosts,
)
from tests.unit.connectors.sources.test_salesforce_field_security import (
    ANA,
    BO,
    CASE,
    GUS,
    PRODUCT,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL, TASK
from tests.unit.connectors.sources.test_salesforce_without_chatter import (
    _a_world,
    _World,
)

if TYPE_CHECKING:
    from collections.abc import Callable

KINDS = {"product": [PRODUCT], "deal": [DEAL, QUIET_DEAL], "case": [CASE, QUIET_CASE], "task": [TASK]}
SPOKEN_OF = sorted([*KINDS["deal"], *KINDS["case"]])
EVERYTHING = sorted(record for records in KINDS.values() for record in records)
MADE_OR_ON_ITS_WAY = ("COMPLETED", "QUEUED", "IN_PROGRESS")
TEXT_ROWS = ("products_texts", "deals_texts", "cases_texts", "tasks_texts")


@pytest.fixture
async def indexed(monkeypatch: pytest.MonkeyPatch) -> _World:
    """Everything was read and indexed an hour ago."""
    world = _a_world(monkeypatch)
    await world.sync_and_index()
    assert sorted(record for record in EVERYTHING if world.found(record)) == EVERYTHING
    world.settle()
    return world


def _forget(world: _World, *keys: str) -> None:
    for name in [name for name in world.trash.graph.sync_points if name.rpartition("/")[2] in keys]:
        del world.trash.graph.sync_points[name]


def _only_since(world: _World, year: int) -> None:
    """The admin chooses to sync what was created since then."""
    start = int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    world.config["filters"] = {"sync": {"values": {
        "created": {"operator": "is_after", "type": "datetime", "value": {"start": start, "end": None}}}}}


class TestWhereNothingChanged:
    async def test_no_text_is_made_again_and_every_record_stays_linked(self, indexed: _World) -> None:
        texts = {record: indexed.found(record) for record in EVERYTHING}
        for _ in range(2):
            indexed.org.asked.clear()
            await indexed.full_sync()

            assert (indexed.sent_again(), indexed.unseen, indexed.problems()) == ([], [], [])
            assert set(EVERYTHING) <= set(indexed.trash.written), "they are linked because they were written"
            assert {record: indexed.found(record) for record in EVERYTHING} == texts
            assert len(indexed.queries_for_what_was_said()) == 4, "as in a quiet normal sync"
            assert indexed.org.feeds_asked == []
            indexed.settle()

        await indexed.sync()
        assert (indexed.trash.written, indexed.sent_again()) == ([], [])

    async def test_nor_of_a_record_people_spoke_of_after_its_last_change(self, indexed: _World) -> None:
        """Its stored text has the date of what they said, and the record itself an older one."""
        indexed.org.post(DEAL, "Last words", at=indexed.org.later())
        indexed.org.comment(CASE, "Last words", at=indexed.org.later())
        await indexed.sync_and_index()
        assert "Last words" in indexed.found(DEAL)
        assert "Last words" in indexed.found(CASE)
        indexed.settle()

        for _ in range(2):
            await indexed.full_sync()
            assert (indexed.sent_again(), indexed.unseen) == ([], [])
            indexed.settle()

        await indexed.sync()
        assert (indexed.trash.written, indexed.sent_again()) == ([], [])

    async def test_nor_after_some_quiet_weeks(self, indexed: _World) -> None:
        """Salesforce forgets after 15 days which posts were deleted. Each normal sync looked at that, and noted it."""
        for _ in range(3):
            indexed.org.hours += 10 * 24
            await indexed.sync()
        indexed.org.hours += 10 * 24

        await indexed.full_sync()

        assert indexed.sent_again() == []

    async def test_nor_of_one_whose_price_is_another_by_now(self, indexed: _World) -> None:
        """The price is on the product, and no text says it."""
        indexed.connector._fetch_standard_pricebook_prices = AsyncMock(return_value={PRODUCT: 12.5})

        await indexed.full_sync()

        assert indexed.stored(PRODUCT)["listPrice"] == 12.5
        assert indexed.sent_again() == []

    async def test_what_salesforce_no_longer_has_is_not_written(self, indexed: _World) -> None:
        del indexed.org.rows["Case"][QUIET_CASE]

        await indexed.full_sync()

        assert (indexed.sent_again(), indexed.unseen) == ([], [QUIET_CASE])


class TestWhatChanged:
    """Since the last sync, or while a sync could not read it: exactly that is made again."""

    @pytest.mark.parametrize("failed_sync_before", [False, True])
    @pytest.mark.parametrize(("sobject", "record"), [
        ("Product2", PRODUCT), ("Opportunity", DEAL), ("Case", CASE), ("Task", TASK),
    ], ids=KINDS)
    async def test_a_record(self, indexed: _World, sobject: str, record: str, *, failed_sync_before: bool) -> None:
        indexed.org.edit(sobject, record, Description="New words", LastModifiedDate=indexed.org.later())
        if failed_sync_before:
            indexed.org.refused = {sobject: (503, "SERVER_UNAVAILABLE")}
            with pytest.raises(IncompleteSyncError):
                await indexed.connector.run_sync()
            indexed.settle()
            indexed.org.refused = {}

        await indexed.full_sync()

        assert (indexed.sent_again(), indexed.unseen) == ([record], [])
        indexed.org.asked.clear()
        await indexed.index()
        assert "New words" in indexed.found(record)
        others = [other for other in SPOKEN_OF if other != record]
        assert not [q for q in indexed.org.asked if any(other in q for other in others)], "nothing is read of another"

    @pytest.mark.parametrize("full", [True, False], ids=["full sync", "normal sync"])
    @pytest.mark.parametrize(("sobject", "record"), [
        ("Product2", PRODUCT), ("Opportunity", DEAL), ("Case", CASE), ("Task", TASK),
    ], ids=KINDS)
    async def test_a_record_an_automated_process_changed(self, indexed: _World, sobject: str, record: str, *, full: bool) -> None:
        """Salesforce moves its SystemModstamp then, and maybe not its LastModifiedDate."""
        indexed.org.edit(sobject, record, Description="New words")

        await (indexed.full_sync() if full else indexed.sync())

        assert indexed.sent_again() == [record]
        await indexed.index()
        assert "New words" in indexed.found(record)

    @pytest.mark.parametrize("full", [True, False], ids=["full sync", "normal sync"])
    async def test_what_people_said_before_a_sync_that_read_only_the_deals(self, indexed: _World, *, full: bool) -> None:
        """One list serves deals and cases, and now the cases need an older one."""
        indexed.org.post(CASE, "New words", at=indexed.org.later())
        indexed.org.hours += 1
        indexed.org.refused = {"Case": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await indexed.connector.run_sync()
        indexed.settle()
        indexed.org.refused = {}

        await (indexed.full_sync() if full else indexed.sync())

        assert indexed.sent_again() == [CASE]
        await indexed.index()
        assert "New words" in indexed.found(CASE)

    async def test_what_such_a_process_changed_comes_with_a_reindex_too(self, indexed: _World) -> None:
        indexed.trash.processor.reindex_existing_records = AsyncMock()      # for a deal that is as it was: only its text
        for amount in (60000.0, 70000.0):
            indexed.org.edit("Opportunity", DEAL, Amount=amount)
            await indexed.connector.reindex_records(
                [await indexed.trash.processor.get_record_by_external_id(indexed.connector.connector_id, DEAL)])
            assert indexed.stored(DEAL)["amount"] == amount
        await indexed.index()

        await indexed.full_sync()
        assert indexed.sent_again() == [], "once"

    @pytest.mark.parametrize("record", [DEAL, CASE])
    @pytest.mark.parametrize(("change", "says", "no_longer"), POST_CHANGES.values(), ids=POST_CHANGES)
    async def test_what_people_say_of_a_record(
        self, indexed: _World, record: str, change: Callable[[_OrgWithPosts, str, str, str], None],
        says: tuple[str, ...], no_longer: tuple[str, ...],
    ) -> None:
        indexed.org.post(record, "Other words", at=indexed.org.later())
        post = indexed.org.post(record, "First words", at=indexed.org.later())
        reply = indexed.org.reply(post, "First answer", at=indexed.org.later())
        await indexed.sync_and_index()
        assert "First answer" in indexed.found(record)
        indexed.settle()

        change(indexed.org, record, post, reply)
        await indexed.full_sync()

        assert (indexed.sent_again(), indexed.unseen) == ([record], [])
        await indexed.index()
        assert not [words for words in says if words not in indexed.found(record)]
        assert not [words for words in no_longer if words in indexed.found(record)]
        indexed.settle()

        await indexed.full_sync()
        assert indexed.sent_again() == [], "once"

    @pytest.mark.parametrize("full", [True, False], ids=["full sync", "normal sync"])
    @pytest.mark.parametrize(("to", "what"), [
        (QUIET_DEAL, "Opportunity"), (CASE, "Case"), ("701000000000001AAA", "Campaign"), (None, None),
    ], ids=["another deal", "a case", "a campaign", "nothing"])
    async def test_a_logged_call_that_was_on_the_wrong_deal(
        self, indexed: _World, to: str | None, what: str | None, *, full: bool,
    ) -> None:
        """Somebody corrects that, and the first deal no longer says it."""
        says = ("Call with Bo", "He is cross", "No wonder")
        indexed.org.log_a_call(DEAL, "He is cross", "No wonder")
        indexed.org.edit("Task", CALL)
        await indexed.sync_and_index()
        assert all(words in indexed.found(DEAL) for words in says)
        indexed.settle()

        indexed.org.edit("Task", CALL, WhatId=to, What={"Type": what} if to else None, LastModifiedDate=indexed.org.later())
        await (indexed.full_sync() if full else indexed.sync())

        corrected = sorted({DEAL, to} & set(SPOKEN_OF))
        assert [record for record in indexed.sent_again() if record != CALL] == corrected
        await indexed.index()
        assert not [words for words in says if words in indexed.found(DEAL)]
        assert indexed.with_posts(DEAL)
        if to in SPOKEN_OF:
            assert all(words in indexed.found(to) for words in says)
        indexed.settle()

        # The call went in the minutes that this one reads again, and nobody can tell that the text was made after that.
        await indexed.full_sync()
        assert set(indexed.sent_again()) <= {DEAL}
        await indexed.index()
        indexed.settle()
        await indexed.full_sync()
        assert indexed.sent_again() == [], "not with every full sync"

    async def test_a_post_that_came_and_went_without_a_trace(self, indexed: _World) -> None:
        """A sync that did not get to the end of the deals had it in the text. No list names it any more."""
        for deal in (DEAL, QUIET_DEAL):
            indexed.org.post(deal, "Said by mistake", at=indexed.org.later())
        indexed.org.cut_short = "SELECT Id, Name, AccountId"
        await indexed.connector.run_sync()
        await indexed.index()
        assert ["Said by mistake" in indexed.found(deal) for deal in (DEAL, QUIET_DEAL)] == [True, False], "one was cut off"
        indexed.settle()
        indexed.org.cut_short = None
        indexed.org.rows["FeedItem"] = {
            key: row for key, row in indexed.org.rows["FeedItem"].items() if row["Body"] != "Said by mistake"}

        await indexed.full_sync()

        assert indexed.sent_again() == [DEAL]
        await indexed.index()
        assert "Said by mistake" not in indexed.found(DEAL)

    @pytest.mark.parametrize(("change", "says", "no_longer"), COMMENT_CHANGES.values(), ids=COMMENT_CHANGES)
    async def test_what_people_write_on_a_case(
        self, indexed: _World, change: Callable[[_OrgWithPosts, str], object], says: tuple[str, ...], no_longer: tuple[str, ...],
    ) -> None:
        first = indexed.org.comment(CASE, "First words", at=indexed.org.later())
        await indexed.sync_and_index()
        assert "First words" in indexed.found(CASE)
        indexed.settle()

        change(indexed.org, first)
        await indexed.full_sync()

        assert indexed.sent_again() == [CASE]
        await indexed.index()
        assert not [words for words in says if words not in indexed.found(CASE)]
        assert not [words for words in no_longer if words in indexed.found(CASE)]

    @pytest.mark.parametrize("found_by", ["a full sync", "a normal sync"])
    @pytest.mark.parametrize(("field", "record", "words", "kinds"), [
        ("Product2.Description", PRODUCT, "to make", ["product"]), ("Opportunity.Description", DEAL, "discount", ["deal"]),
        ("Case.Description", CASE, "Serial number", ["case"]), ("Task.Description", TASK, "settle", ["task", "deal", "case"]),
    ], ids=KINDS)
    async def test_what_salesforce_hides_from_somebody(
        self, indexed: _World, field: str, record: str, words: str, kinds: list[str], found_by: str,
    ) -> None:
        """And what it shows them again. The texts of deals and cases say what a logged call says, which is a task."""
        sync = indexed.full_sync if found_by == "a full sync" else indexed.sync
        may_say_it = sorted(one for kind in kinds for one in KINDS[kind])
        assert words in indexed.found(record)

        indexed.org.hide(field)
        await sync()
        assert indexed.found(record) == "", "before any new text is made"
        assert (indexed.sent_again(), indexed.unseen) == (may_say_it, [])
        await indexed.index()
        assert indexed.found(record)
        assert words not in indexed.found(record)
        indexed.settle()

        await indexed.full_sync()
        assert indexed.sent_again() == [], "once"

        indexed.org.show(field)
        await sync()
        assert indexed.sent_again() == may_say_it
        await indexed.index()
        assert words in indexed.found(record)
        indexed.settle()

        await indexed.full_sync()
        assert indexed.sent_again() == [], "once"

    async def test_what_was_taken_out_and_not_made_again_yet(self, indexed: _World) -> None:
        """Salesforce shows the field again before the deals could be read without it."""
        indexed.org.hide("Opportunity.Amount")
        indexed.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await indexed.connector.run_sync()
        assert indexed.stored(DEAL).get("amount") is None
        indexed.settle()

        indexed.org.show("Opportunity.Amount")
        indexed.org.refused = {}
        await indexed.full_sync()

        assert indexed.stored(DEAL)["amount"] == 50000.0
        assert set(KINDS["deal"]) <= set(indexed.sent_again())

    async def test_what_only_employees_may_read_once_a_partner_has_an_account(self, indexed: _World) -> None:
        indexed.org.post(DEAL, "Our lowest price is 9", at=indexed.org.later(), Visibility="InternalUsers")
        await indexed.connect(BO, "Standard")
        await indexed.sync_and_index()
        assert "Our lowest price is 9" in indexed.found(DEAL)
        indexed.settle()

        await indexed.connect(GUS, "PowerPartner")
        await indexed.full_sync()

        assert indexed.found(DEAL) == ""
        assert indexed.sent_again() == SPOKEN_OF
        await indexed.index()
        assert "Our lowest price is 9" not in indexed.found(DEAL)


class TestATextThatIsNotThere:
    @pytest.mark.parametrize("record", [PRODUCT, DEAL, CASE, TASK], ids=KINDS)
    @pytest.mark.parametrize("status", [s.value for s in ProgressStatus if s.value not in MADE_OR_ON_ITS_WAY])
    async def test_it_is_tried_again(self, indexed: _World, record: str, status: str) -> None:
        indexed.trash.row(record)["indexingStatus"] = status

        await indexed.full_sync()

        assert indexed.sent_again() == [record]

    @pytest.mark.parametrize("record", [PRODUCT, DEAL, CASE, TASK], ids=KINDS)
    @pytest.mark.parametrize("status", ["QUEUED", "IN_PROGRESS"])
    async def test_one_that_is_on_its_way_is_not_asked_for_twice(self, indexed: _World, record: str, status: str) -> None:
        indexed.trash.row(record)["indexingStatus"] = status

        await indexed.full_sync()

        assert (indexed.sent_again(), indexed.trash.row(record)["indexingStatus"]) == ([], status)

    async def test_what_somebody_stopped_stays_so(self, indexed: _World) -> None:
        indexed.trash.row(DEAL).update(indexingStatus="FAILED", reason=INDEXING_STOPPED)

        await indexed.full_sync()

        assert (indexed.sent_again(), indexed.trash.row(DEAL)["reason"]) == ([], INDEXING_STOPPED)

    async def test_where_people_choose_what_is_indexed_it_is_their_choice(self, indexed: _World) -> None:
        indexed.choose_by_hand()
        indexed.trash.row(DEAL)["indexingStatus"] = "AUTO_INDEX_OFF"

        await indexed.full_sync()

        assert (indexed.sent_again(), indexed.trash.row(DEAL)["indexingStatus"]) == ([], "AUTO_INDEX_OFF")
        assert indexed.trash.row(CASE)["indexingStatus"] == "COMPLETED"


class TestWhenAllOfThemAreMadeAgain:
    """What is known of the texts no longer holds, or never did."""

    async def _all_are_made_again_once(self, world: _World, records: list[str]) -> None:
        await world.full_sync()
        assert [record for record in world.sent_again() if record in EVERYTHING] == sorted(records)
        world.settle()
        await world.full_sync()
        assert world.sent_again() == [], "once"

    @pytest.mark.parametrize("syncs", [0, 2])
    async def test_after_an_earlier_version(self, indexed: _World, syncs: int) -> None:
        """It noted nothing, and deleted posts and old case comments may be in, or missing from, what it made."""
        _forget(indexed, *TEXT_ROWS, "discussions")
        for _ in range(syncs):
            await indexed.sync()
            indexed.settle()

        await self._all_are_made_again_once(indexed, EVERYTHING)

    async def test_when_an_earlier_version_ran_for_a_day(self, indexed: _World) -> None:
        """It moved the checkpoints. Nobody knows how it made its texts, nor what it did not notice, as that a post was
        deleted."""
        [post, *_] = indexed.org.rows["FeedItem"]
        record = indexed.org.rows["FeedItem"][post]["ParentId"]
        indexed.org.delete(post)
        indexed.settle()
        for key in ("deals", "cases", "products", "tasks"):
            indexed.point(key)["lastSyncTimestamp"] = indexed.now()
        await indexed.sync()
        assert indexed.sent_again() == []
        indexed.settle()

        await self._all_are_made_again_once(indexed, EVERYTHING)

        await indexed.index()
        assert "Words on" not in await indexed.said(record)

    @pytest.mark.parametrize("hidden_until_then", [False, True])
    async def test_when_another_filter_was_set(self, indexed: _World, *, hidden_until_then: bool) -> None:
        """A text from before can be of a record the last syncs left out."""
        if hidden_until_then:
            indexed.org.hide("Opportunity.Description")
            await indexed.sync_and_index()
            indexed.settle()
            indexed.org.show("Opportunity.Description")
        _only_since(indexed, 2020)

        await self._all_are_made_again_once(indexed, EVERYTHING)

    async def test_when_the_connector_is_signed_in_as_somebody_else(self, indexed: _World) -> None:
        """Who sees other records, fields and posts."""
        self._sign_in(indexed, GUS)

        await self._all_are_made_again_once(indexed, EVERYTHING)

    async def test_when_what_a_text_says_is_another_by_now(self, indexed: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(connector, "_TEXTS_VERSION", connector._TEXTS_VERSION + 1)

        await self._all_are_made_again_once(indexed, EVERYTHING)

    async def test_when_the_connected_user_may_see_one_more_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = _a_world(monkeypatch)
        world.org.unlisted = {"Case.Description"}
        await world.sync_and_index()
        assert "Serial number" not in world.found(CASE)
        world.settle()

        world.org.unlisted = set()
        await self._all_are_made_again_once(world, KINDS["case"])

        await world.index()
        assert "Serial number" in await world.said(CASE)

    @pytest.mark.parametrize("syncs_after", [0, 1, 3])
    @pytest.mark.parametrize(("field", "words", "kinds"), [
        ("Opportunity.Description", "discount", ["deal"]), ("Task.Description", "He is cross", ["deal", "case", "task"]),
    ], ids=["of deals", "of tasks"])
    async def test_when_the_connected_user_lacked_a_field_for_a_while(
        self, indexed: _World, field: str, words: str, kinds: list[str], syncs_after: int,
    ) -> None:
        """Without a licence. Salesforce does not give it then, and a deal is edited meanwhile."""
        indexed.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        indexed.org.log_a_call(DEAL, "He is cross")
        await indexed.sync_and_index()
        assert words in await indexed.said(DEAL)
        indexed.settle()
        indexed.org.unlisted = {field}
        indexed.org.edit("Opportunity", DEAL, Amount=2.0, LastModifiedDate=indexed.org.later())
        await indexed.sync_and_index()
        assert indexed.found(DEAL)
        assert words not in indexed.found(DEAL)
        indexed.settle()

        indexed.org.unlisted = set()
        for _ in range(syncs_after):
            await indexed.sync_and_index()
            indexed.settle()

        await self._all_are_made_again_once(indexed, [record for kind in kinds for record in KINDS[kind]])

    @staticmethod
    def _sign_in(world: _World, user: str) -> None:
        async def sign_in(*_: object) -> None:
            await world.connector._register_authenticated_identity("59.0")

        world.connector._sync_user_list.side_effect = sign_in
        world.config["credentials"] = {"id": f"https://login.salesforce.com/id/00D000000000001AAA/{user}"}

    @pytest.mark.parametrize("licence", [True, False])
    @pytest.mark.parametrize("syncs_after", [0, 2])
    async def test_when_somebody_else_was_signed_in_for_a_while(self, indexed: _World, syncs_after: int, *, licence: bool) -> None:
        """Who sees no tasks, and so not what was said in a call."""
        if not licence:
            indexed.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        indexed.org.log_a_call(DEAL, "He is cross")
        self._sign_in(indexed, ANA)
        await indexed.full_sync()
        await indexed.index()
        assert "He is cross" in indexed.found(DEAL)
        indexed.settle()

        self._sign_in(indexed, BO)
        indexed.org.sees_tasks = False
        indexed.org.edit("Opportunity", DEAL, Amount=2.0, LastModifiedDate=indexed.org.later())
        await indexed.sync_and_index()
        assert "He is cross" not in indexed.found(DEAL)
        indexed.settle()

        self._sign_in(indexed, ANA)
        indexed.org.sees_tasks = True
        for _ in range(syncs_after):
            await indexed.sync_and_index()
            indexed.settle()

        await self._all_are_made_again_once(indexed, EVERYTHING)

    async def test_when_their_sync_stopped_half_way(self, indexed: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        """It had made one text, and did not get to the end of the deals, where it notes what it has done."""
        indexed.org.log_a_call(DEAL, "He is cross")
        self._sign_in(indexed, ANA)
        await indexed.full_sync()
        await indexed.index()
        indexed.settle()
        write = indexed.trash.processor.on_record_content_update

        async def write_the_last(*given: object, **how: object) -> object:
            indexed.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}
            return await write(*given, **how)

        self._sign_in(indexed, BO)
        indexed.org.sees_tasks = False
        indexed.org.edit("Opportunity", DEAL, Amount=2.0, LastModifiedDate=indexed.org.later())
        indexed.org.post(QUIET_DEAL, "Last words", at=indexed.org.later())      # a deal that is asked for after that
        with monkeypatch.context() as patch:
            patch.setattr(indexed.trash.processor, "on_record_content_update", write_the_last)
            with pytest.raises(IncompleteSyncError, match="Opportunity"):
                await indexed.connector.run_sync()
        assert indexed.sent_again() == [DEAL]
        indexed.org.refused = {}
        await indexed.index()
        assert "He is cross" not in indexed.found(DEAL)
        indexed.settle()

        self._sign_in(indexed, ANA)
        indexed.org.sees_tasks = True
        await indexed.full_sync()
        await indexed.index()

        assert "He is cross" in indexed.found(DEAL)

    async def test_after_a_pause_longer_than_salesforce_keeps_what_was_deleted(self, indexed: _World) -> None:
        """Then no list says that a post is gone. Nobody posts on a task or a product."""
        for row in indexed.org.rows["FeedItem"].values():
            row["Body"] = "Nobody saw this change"
        indexed.org.hours += 15 * 24

        await self._all_are_made_again_once(indexed, SPOKEN_OF)

    async def test_when_the_connected_user_may_not_list_posts(self, indexed: _World) -> None:
        """Nobody knows then which ones changed. So deals and cases are made again with each full sync, as before."""
        indexed.org.lists_posts = False
        for _ in range(2):
            await indexed.full_sync()
            assert indexed.sent_again() == SPOKEN_OF
            assert indexed.unseen == []
            indexed.settle()


    async def test_when_they_may_not_and_nobody_had_posted_yet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = _a_world(monkeypatch)
        world.nobody_posted_on(*SPOKEN_OF)
        world.org.lists_posts = False
        await world.sync_and_index()
        world.settle()
        world.org.post(QUIET_DEAL, "The first words ever", at=world.org.later())

        await world.full_sync()
        await world.index()

        assert "The first words ever" in world.found(QUIET_DEAL)


class TestAFullSyncThatIsRunAgain:
    async def test_what_an_import_read_before_it_stopped_is_not_read_twice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The platform clears the checkpoints again for it."""
        world = _a_world(monkeypatch)
        world.org.refused = {"Case": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await world.full_sync()
        await world.index()
        assert world.with_posts(DEAL, QUIET_DEAL)
        world.trash.events.clear()

        world.org.refused = {}
        await world.full_sync()

        assert [record for record in world.sent_again() if record in EVERYTHING] == sorted([CASE, QUIET_CASE, TASK])
        assert world.unseen == []

    async def test_what_changed_meanwhile_is(self, indexed: _World) -> None:
        indexed.org.refused = {"Case": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await indexed.full_sync()
        assert indexed.sent_again() == []
        indexed.settle()
        indexed.org.post(DEAL, "New words", at=indexed.org.later())
        indexed.org.edit("Case", QUIET_CASE, Description="New words", LastModifiedDate=indexed.org.later())

        indexed.org.refused = {}
        await indexed.full_sync()

        assert indexed.sent_again() == sorted([DEAL, QUIET_CASE])
