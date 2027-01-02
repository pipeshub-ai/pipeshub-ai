"""While Chatter is switched off, deals and cases are indexed without their posts. Once it is on again, they get them back.

Salesforce hides every post then, and has all of them again afterwards, and no deal or case changes with either. So the sync that
finds Chatter again has to know which texts lack something. The indexer is played too (test_salesforce_hidden_values.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce import connector
from app.services.graph_db.common.record_visibility import indexed_copy_fields
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support import trash_store
from tests.support.trash_store import TrashStore
from tests.unit.connectors.sources import test_salesforce_hidden_values
from tests.unit.connectors.sources.test_salesforce_discussions import (
    COMMENT_CHANGES,
    QUIET_CASE,
    QUIET_DEAL,
    _change_everything,
    _OrgWithPosts,
)
from tests.unit.connectors.sources.test_salesforce_field_security import CASE, _linked
from tests.unit.connectors.sources.test_salesforce_hidden_values import STATES, _Indexed
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL

if TYPE_CHECKING:
    from collections.abc import Callable

EVERY = (DEAL, QUIET_DEAL, CASE, QUIET_CASE)
COMPLETED = ProgressStatus.COMPLETED.value
HOUR_MS = 60 * 60 * 1000


class _World(_Indexed):
    def settle(self) -> None:
        """Another hour passes."""
        super().settle()
        self.org.hours += 1

    def now(self) -> int:
        return get_epoch_timestamp_in_ms() + self.org.hours * HOUR_MS

    def change(self) -> None:
        """A deal and a case are edited, and somebody comments on the case."""
        self.org.edit("Opportunity", DEAL, Amount=70000.0, LastModifiedDate=self.org.later())
        self.org.edit("Case", CASE, Subject="Leaking valve", LastModifiedDate=self.org.later())
        self.org.comment(CASE, "Written meanwhile", at=self.org.later())

    def nobody_posted_on(self, *records: str) -> None:
        for kind in ("FeedItem", "FeedComment"):
            self.org.rows[kind] = {key: row for key, row in self.org.rows[kind].items() if row["ParentId"] not in records}

    def with_posts(self, *records: str) -> bool:
        """Whether search finds the post and the answer of each of these records."""
        return all(f"{said} on {record}" in self.found(record) for record in records for said in ("Words", "Answer"))

    def without_posts(self, *records: str) -> bool:
        """Whether it finds a text of each that has neither."""
        return all(self.found(record) and " on 00" not in self.found(record) and " on 500" not in self.found(record)
                   for record in records)


def _a_world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """With a post and an answer on every deal and case."""
    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", _linked, raising=False)
    world = _World()
    for reads_the_clock in (connector, trash_store, test_salesforce_hidden_values):
        monkeypatch.setattr(reads_the_clock, "get_epoch_timestamp_in_ms", world.now)
    for record in EVERY:
        world.org.reply(world.org.post(record, f"Words on {record}"), f"Answer on {record}")
    return world


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _a_world(monkeypatch)


@pytest.fixture
async def posted(world: _World) -> _World:
    """Every deal and case was indexed with its posts, an hour ago."""
    await world.sync_and_index()
    assert world.with_posts(*EVERY)
    world.settle()
    return world


@pytest.fixture
async def off(posted: _World) -> _World:
    """Then Chatter was switched off for the whole org, and a deal and a case changed."""
    posted.org.chatter = False
    posted.change()
    await posted.sync_and_index()
    return posted


class TestWhileItIsOff:
    async def test_what_changes_is_indexed_without_posts_and_the_rest_keeps_its_text(self, off: _World) -> None:
        assert off.without_posts(DEAL, CASE)
        assert off.with_posts(QUIET_DEAL, QUIET_CASE)
        assert "Leaking valve" in off.found(CASE)
        [problem] = off.problems()
        assert "no longer gives the connected user any Chatter posts" in problem
        assert "the next sync brings them back" in problem
        assert off.org.feeds_asked == []

    async def test_deals_cases_tasks_and_files_keep_coming(self, posted: _World) -> None:
        posted.org.chatter = False

        await _change_everything(posted)

        [problem] = posted.problems()
        assert "no longer gives the connected user any Chatter posts" in problem

    @pytest.mark.parametrize("had_chatter", [True, False], ids=["switched off", "never there"])
    @pytest.mark.parametrize(("change", "says", "no_longer"), COMMENT_CHANGES.values(), ids=COMMENT_CHANGES)
    async def test_case_comments_do_not_need_it(
        self, world: _World, change: Callable[[_OrgWithPosts, str], object], says: tuple[str, ...], no_longer: tuple[str, ...],
        *, had_chatter: bool,
    ) -> None:
        world.org.chatter = had_chatter
        first = world.org.comment(CASE, "First words")
        await world.sync_and_index()
        assert "First words" in world.found(CASE)
        assert world.with_posts(CASE) == had_chatter
        world.settle()

        world.org.chatter = False
        change(world.org, first)
        await world.sync()

        assert world.trash.written == [CASE]
        await world.index()
        assert not [words for words in says if words not in world.found(CASE)]
        assert not [words for words in no_longer if words in world.found(CASE)]
        assert world.org.feeds_asked == []

    @pytest.mark.parametrize("syncs_before", [0, 1])
    async def test_a_full_sync_takes_the_posts_out_of_every_text(self, posted: _World, syncs_before: int) -> None:
        """As the notice says, for who switched it off on purpose."""
        posted.org.chatter = False
        for _ in range(syncs_before):
            await posted.sync()
            assert len(posted.problems()) == 1
            posted.settle()
        await posted.full_sync()
        assert posted.sent_again() == sorted(EVERY)
        assert posted.problems() == [], "it does what the notice says"
        await posted.index()
        assert posted.without_posts(*EVERY)
        posted.settle()

        for sync in (posted.sync, posted.full_sync):
            await sync()
            assert (posted.sent_again(), posted.problems()) == ([], []), "once"
            posted.settle()

    async def test_one_that_stops_between_deals_and_cases_goes_on_when_it_is_run_again(self, posted: _World) -> None:
        posted.org.chatter = False
        posted.org.refused = {"Case": (503, "SERVER_UNAVAILABLE")}
        with pytest.raises(IncompleteSyncError):
            await posted.full_sync()
        await posted.index()
        assert posted.without_posts(DEAL, QUIET_DEAL)
        posted.settle()

        posted.org.refused = {}
        await posted.full_sync()

        assert posted.sent_again() == sorted([CASE, QUIET_CASE])
        await posted.index()
        assert posted.without_posts(*EVERY)

    async def test_a_full_sync_that_makes_them_all_again_for_another_reason_does_so_too(self, posted: _World) -> None:
        """Nobody is told afterwards that there are posts left to take out."""
        posted.org.chatter = False
        posted.org.hide("Opportunity.Description")
        posted.org.hide("Case.Description")
        await posted.full_sync()
        await posted.index()
        assert posted.without_posts(*EVERY)
        posted.settle()

        await posted.sync()

        assert (posted.sent_again(), posted.problems()) == ([], [])


class TestOnceItIsOnAgain:
    async def test_the_next_sync_brings_the_posts_back(self, off: _World) -> None:
        off.settle()
        text = off.found(DEAL)
        broker = off.trash.processor.messaging_producer
        broker.send_messages.reset_mock()

        off.org.chatter = True
        await off.sync()

        assert off.sent_again() == sorted([DEAL, CASE]), "and not those that have theirs"
        assert [message["payload"]["automatic"] for call in broker.send_messages.await_args_list
                for _, message in call.args[1]] == [True, True], "nobody asked for them"
        assert off.trash.written == [], "nothing else of them is written"
        assert off.found(DEAL) == text, "search goes on with this one until then"
        assert off.problems() == []
        await off.index()
        assert off.with_posts(DEAL, CASE)
        assert "Written meanwhile" in off.found(CASE)
        off.settle()

        off.org.asked.clear()
        await off.sync()
        assert (off.trash.written, off.sent_again(), off.problems()) == ([], [], []), "once"
        assert len(off.queries_for_what_was_said()) == 4, "as in every quiet sync"

    async def test_they_are_owed_until_they_are_sent(self, off: _World) -> None:
        off.settle()
        off.org.chatter = True
        broker = off.trash.processor.messaging_producer
        sends, broker.send_messages.side_effect = broker.send_messages.side_effect, lambda _, messages: [False] * len(messages)
        with pytest.raises(ConnectionError):
            await off.connector.run_sync()
        assert off.sent_again() == []
        off.settle()

        broker.send_messages.side_effect = sends
        await off.sync()

        assert off.sent_again() == sorted([DEAL, CASE])

    async def test_it_brings_no_others_where_nobody_had_posted_yet_at_the_import(self, world: _World) -> None:
        world.nobody_posted_on(*EVERY)
        await world.sync_and_index()
        world.settle()
        await world.sync()
        world.settle()
        world.org.post(QUIET_DEAL, "The first words ever", at=world.org.later())
        await world.sync_and_index()
        assert "The first words ever" in world.found(QUIET_DEAL)
        for _ in range(2):      # a sync lists what is new since five minutes before the last one
            world.settle()
            await world.sync()
        world.org.chatter = False
        world.change()
        await world.sync_and_index()
        world.settle()

        world.org.chatter = True
        await world.sync()

        assert world.sent_again() == sorted([DEAL, CASE]), "and not the one that has its post"

    async def test_it_can_be_off_twice(self, off: _World) -> None:
        for _ in range(2):
            off.settle()
            off.org.chatter = True
            await off.sync_and_index()
            assert off.with_posts(*EVERY)
            off.settle()

            off.org.chatter = False
            off.org.edit("Opportunity", DEAL, Amount=80000.0, LastModifiedDate=off.org.later())
            await off.sync_and_index()
            assert off.without_posts(DEAL)
            assert off.with_posts(CASE)

    async def test_every_text_since_then_gets_them_back(self, off: _World) -> None:
        """Also the first one, when others follow an hour later."""
        off.settle()
        off.org.edit("Opportunity", QUIET_DEAL, Amount=80000.0, LastModifiedDate=off.org.later())
        await off.sync_and_index()
        assert off.without_posts(DEAL, CASE, QUIET_DEAL)
        off.settle()

        off.org.chatter = True
        await off.sync_and_index()

        assert off.with_posts(*EVERY)

    async def test_the_clock_of_the_service_that_finished_a_text_may_be_a_little_behind(self, off: _World) -> None:
        for record in (DEAL, CASE):
            off.trash.row(record)["lastIndexTimestamp"] -= 30_000
        off.settle()

        off.org.chatter = True
        await off.sync_and_index()

        assert off.with_posts(*EVERY)

    async def test_a_text_that_is_made_without_posts_even_then_is_made_again(self, off: _World) -> None:
        """Another process asked Salesforce a moment before, and does not ask again within the hour."""
        off.settle()
        off.org.chatter = True
        other = off.another_process()
        other._posts_refused = (off.now(), False)
        broker = off.trash.processor.messaging_producer
        sends = broker.send_messages.side_effect

        async def while_the_other_reads(topic: str, messages: list[tuple[str, dict]]) -> list[bool]:
            off._texts[DEAL] = await off.text(DEAL, other)
            return await sends(topic, messages)

        broker.send_messages.side_effect = while_the_other_reads
        await off.sync()
        broker.send_messages.side_effect = sends
        assert off.without_posts(DEAL)
        off.trash.row(DEAL)["lastIndexTimestamp"] = off.now()
        off.trash.events.clear()

        await off.sync()

        assert DEAL in off.sent_again()

    async def test_a_deal_that_was_deleted_meanwhile_is_left_alone(self, off: _World) -> None:
        off.org.delete(DEAL)
        await off.sync()
        off.settle()

        off.org.chatter = True
        await off.sync()

        assert off.sent_again() == [CASE]

    async def test_after_a_full_sync_meanwhile_every_deal_and_case_gets_them_back(self, off: _World) -> None:
        await off.full_sync()
        await off.index()
        assert off.without_posts(*EVERY)
        off.settle()

        off.org.chatter = True
        await off.sync_and_index()

        assert off.with_posts(*EVERY)

    async def test_many_texts_are_made_again_with_a_few_queries(self, world: _World) -> None:
        deals = [f"006{number:012}AAA" for number in range(100, 130)]
        for deal in deals:
            world.org.add("Opportunity", deal, Name=f"Deal {deal}", StageName="Open")
            world.org.post(deal, f"A word on {deal}")
        await world.sync_and_index()
        world.org.chatter = False
        await world.full_sync()
        for deal in deals:
            assert "A word on" not in await world.said(deal)
            world.trash.row(deal).update(
                indexingStatus=COMPLETED, lastIndexTimestamp=world.now(), **indexed_copy_fields(COMPLETED))
        world.settle()

        world.org.chatter = True
        await world.sync()
        assert set(deals) <= set(world.sent_again())
        world.org.asked.clear()
        for deal in deals:
            assert f"A word on {deal}" in await world.said(deal)

        assert len(world.queries_for_what_was_said()) <= 5

    async def test_a_full_sync_that_finds_it_again_makes_each_of_them_once(self, off: _World) -> None:
        off.settle()
        off.org.chatter = True
        await off.full_sync()
        assert off.sent_again() == sorted([DEAL, CASE]), "and not those that have theirs"
        await off.index()
        assert off.with_posts(*EVERY)
        off.settle()

        await off.sync()

        assert off.sent_again() == []

    @pytest.mark.parametrize("weeks", [1, 3])
    async def test_a_post_deleted_before_goes_at_the_latest_with_a_full_sync(self, posted: _World, weeks: int) -> None:
        """Salesforce lists what was deleted for two weeks. After that only the text says that there was a post."""
        [post] = [key for key, said in posted.org.rows["FeedItem"].items() if said["ParentId"] == QUIET_DEAL]
        posted.org.delete(post)
        posted.org.chatter = False
        for _ in range(weeks * 7):
            await posted.sync()
            posted.settle()
            posted.org.hours += 23
        if weeks > 2:
            for kind in ("FeedItem", "FeedComment"):
                posted.org.rows[kind] = {key: row for key, row in posted.org.rows[kind].items() if not row["IsDeleted"]}
        posted.org.chatter = True
        await posted.sync()
        assert posted.sent_again() == ([QUIET_DEAL] if weeks < 2 else [])
        await posted.index()
        posted.settle()

        await posted.full_sync()
        await posted.index()

        assert posted.without_posts(QUIET_DEAL)
        assert posted.with_posts(DEAL, CASE, QUIET_CASE)

    async def test_a_post_no_sync_listed_before_comes_too(self, posted: _World) -> None:
        """Its deal does not change, and the syncs after look for what is newer."""
        posted.org.post(QUIET_DEAL, "Last words", at=posted.org.later())
        posted.org.chatter = False
        await posted.sync()
        assert posted.sent_again() == []
        posted.settle()
        await posted.sync()
        posted.settle()

        posted.org.chatter = True
        await posted.sync()

        assert posted.sent_again() == [QUIET_DEAL]
        await posted.index()
        assert "Last words" in posted.found(QUIET_DEAL)

    async def test_a_text_that_is_being_made_is_made_again(self, posted: _World) -> None:
        """It was read without posts, and is not finished yet."""
        posted.org.chatter = False
        posted.change()
        await posted.sync()
        assert "Words on" not in await posted.said(DEAL)
        posted.trash.row(DEAL)["indexingStatus"] = ProgressStatus.IN_PROGRESS.value
        posted.trash.events.clear()

        posted.org.chatter = True
        await posted.sync()

        assert posted.sent_again() == [DEAL], "the case is still to be read"

    async def test_a_text_that_is_only_opened_is_read_again_when_it_is(self, posted: _World) -> None:
        """Nothing indexes that record."""
        posted.org.chatter = False
        await posted.sync()
        posted._texts[DEAL] = await posted.said(DEAL)
        posted.trash.row(DEAL).update(STATES["only opened"], parseNowAt=posted.now())
        posted.trash.row(QUIET_DEAL).update(STATES["only opened"], parseNowAt=posted.now() - HOUR_MS)
        assert posted.without_posts(DEAL)

        posted.org.chatter = True
        await posted.sync()

        assert posted.found(DEAL) == ""
        assert posted.with_posts(QUIET_DEAL), "opened before"
        assert posted.sent_again() == []

    async def test_one_somebody_chose_by_hand_gets_them_back_too(self, posted: _World) -> None:
        posted.choose_by_hand()
        posted.org.chatter = False
        await posted.sync()
        posted._texts[DEAL] = await posted.said(DEAL)
        posted.trash.row(DEAL).update(indexingStatus=COMPLETED, lastIndexTimestamp=posted.now())
        assert posted.without_posts(DEAL)

        posted.org.chatter = True
        await posted.sync_and_index()

        assert posted.with_posts(*EVERY)

    async def test_but_not_where_it_was_switched_off_since(self, posted: _World) -> None:
        """A sync does that when such a record changes. It keeps its text until somebody asks for another."""
        posted.choose_by_hand()
        posted.org.chatter = False
        posted._texts[DEAL] = await posted.said(DEAL)
        posted.trash.row(DEAL).update(
            STATES["switched off"], lastIndexTimestamp=posted.now(), parseNowStatus="STORED", parseNowAt=posted.now())
        assert posted.without_posts(DEAL)

        posted.org.chatter = True
        await posted.sync()

        assert posted.sent_again() == []
        assert posted.without_posts(DEAL), "and it is still found"

    async def test_a_reindex_brings_them_back_without_a_sync(self, off: _World) -> None:
        off.org.chatter = True
        record = await off.trash.processor.get_record_by_external_id(off.connector.connector_id, DEAL)

        await off.connector.reindex_records([record])
        await off.index()

        assert off.with_posts(DEAL)

    async def test_a_user_who_may_not_list_posts_gets_them_back_too(self, world: _World) -> None:
        """Chatter itself is asked for each record."""
        world.org.lists_posts = False
        await world.sync_and_index()
        assert world.with_posts(*EVERY)
        world.settle()
        world.org.chatter = False
        world.change()
        await world.sync_and_index()
        assert world.without_posts(DEAL, CASE)
        world.settle()

        world.org.chatter = True
        await world.sync()

        assert world.sent_again() == sorted([DEAL, CASE])
        await world.index()
        assert world.with_posts(DEAL, CASE)
        world.settle()
        await world.sync()
        assert world.sent_again() == []

    @pytest.mark.parametrize("syncs_meanwhile", [0, 1])
    async def test_posts_from_before_an_import_without_chatter_come_too(self, world: _World, syncs_meanwhile: int) -> None:
        """Nobody knows of them until they can be listed."""
        world.nobody_posted_on(QUIET_DEAL)
        world.org.chatter = False
        await world.sync_and_index()
        assert world.without_posts(*EVERY)
        world.settle()
        for _ in range(syncs_meanwhile):
            await world.sync()
            assert (world.sent_again(), world.problems()) == ([], [])
            world.settle()

        world.org.chatter = True
        await world.sync()

        assert world.sent_again() == sorted([DEAL, CASE, QUIET_CASE]), "and not the one without any"
        await world.index()
        assert world.with_posts(DEAL, CASE, QUIET_CASE)
        world.settle()
        await world.sync()
        assert world.sent_again() == [], "once"

    async def test_a_connector_of_an_earlier_version_that_finds_it_off(self, posted: _World) -> None:
        """Its texts hold posts, and nothing says so."""
        posted.point("discussions").clear()
        posted.org.chatter = False
        await posted.sync()
        posted.settle()
        posted.change()
        await posted.sync_and_index()
        assert posted.without_posts(DEAL, CASE)
        posted.settle()

        posted.org.chatter = True
        await posted.sync_and_index()

        assert posted.with_posts(*EVERY)

    async def test_a_connector_of_an_earlier_version_knows_after_one_sync(self, posted: _World) -> None:
        """That one noted nothing of posts."""
        posted.point("discussions").clear()
        await posted.sync()
        assert posted.sent_again() == []
        posted.settle()
        posted.org.chatter = False
        posted.change()
        await posted.sync_and_index()
        assert posted.without_posts(DEAL, CASE)
        assert len(posted.problems()) == 1
        posted.settle()

        posted.org.chatter = True
        await posted.sync_and_index()

        assert posted.with_posts(*EVERY)


class TestWhereNothingIsMissing:
    async def test_an_org_that_gets_chatter_for_the_first_time_reads_nothing_again(self, world: _World) -> None:
        world.nobody_posted_on(*EVERY)
        world.org.chatter = False
        await world.sync_and_index()
        world.settle()
        world.change()
        await world.sync_and_index()
        assert world.problems() == []
        world.settle()

        world.org.chatter = True
        await world.sync()
        assert (world.trash.written, world.sent_again(), world.problems()) == ([], [], [])
        world.org.post(DEAL, "The first words ever", at=world.org.later())
        await world.sync_and_index()

        assert "The first words ever" in world.found(DEAL)

    async def test_a_user_who_may_list_posts_from_now_on_gets_those_that_changed_meanwhile(self, world: _World) -> None:
        """While they might not, a new post did not bring its deal. The admin was asked for that right."""
        world.org.lists_posts = False
        await world.sync_and_index()
        world.settle()
        world.org.post(QUIET_DEAL, "Nobody listed it", at=world.org.later())
        world.org.comment(CASE, "Case comments are listed", at=world.org.later())
        await world.sync_and_index()
        assert world.trash.written == [CASE]
        world.settle()
        world.org.asked.clear()
        await world.sync()
        assert len([q for q in world.org.asked if " FROM Feed" in q]) == 2, "once for posts and once for answers"
        world.settle()

        world.org.lists_posts = True
        await world.sync()

        assert world.sent_again() == [QUIET_DEAL]
        await world.index()
        assert "Nobody listed it" in world.found(QUIET_DEAL)
        world.settle()
        await world.sync()
        assert world.sent_again() == []


async def test_what_was_not_listed_in_full_is_listed_again(posted: _World) -> None:
    """Salesforce says more posts follow and gives no way to them."""
    posted.org.post(QUIET_DEAL, "Last words", at=posted.org.later())
    posted.org.chatter = False
    await posted.sync()
    posted.settle()
    await posted.sync()
    posted.settle()
    posted.org.chatter = True
    posted.org.cut_short = "SELECT Id, ParentId, CreatedDate, SystemModstamp FROM FeedItem"
    await posted.connector.run_sync()
    assert posted.sent_again() == [], "the one row is the one that is missing"
    posted.settle()

    posted.org.cut_short = None
    await posted.sync()

    assert posted.sent_again() == [QUIET_DEAL]
