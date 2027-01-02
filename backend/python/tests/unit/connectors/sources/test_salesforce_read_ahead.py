"""What was said about many Salesforce records is read in one go, and each text still gets what was said last.

``test_salesforce_discussions.py`` has what the texts say. Here are the limits: of a query, of memory, and of how long
something read ahead may be used.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import HTTPException

from app.connectors.sources.salesforce import discussions
from app.connectors.sources.salesforce.discussions import (
    Discussion,
    DiscussionReader,
    ReadAhead,
)
from app.connectors.sources.salesforce.soql_fields import MAX_QUERY_BYTES, query_bytes

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

DEAL, CASE, TASK = "006000000000001AAA", "500000000000001AAA", "00T000000000001AAA"


def _deals(number: int) -> list[str]:
    return [f"006{n:012}AAA" for n in range(number)]


class _Source:
    """Gives a discussion that says which reading it is of."""

    def __init__(self, *, at_once: int = 150) -> None:
        self.reads: list[list[str]] = []
        self.at_once = at_once
        self.during: Any = None      # what happens while it reads
        self.fails: dict[str, Exception] = {}      # a reading with this record

    async def read(self, record_ids: list[str]) -> dict[str, Discussion]:
        self.reads.append(record_ids)
        await asyncio.sleep(0)
        for broken, error in self.fails.items():
            if broken in record_ids:
                raise error
        if self.during is not None:
            during, self.during = self.during, None
            during()
        return {i: Discussion([{"id": i, "reading": len(self.reads)}]) for i in record_ids[:self.at_once]}


def _reading(discussion: Discussion) -> int:
    return discussion.posts[0]["reading"]


@pytest.fixture
def source() -> _Source:
    return _Source()


@pytest.fixture
def ahead(source: _Source) -> ReadAhead:
    return ReadAhead(source.read)


class TestReadingAhead:
    async def test_the_records_written_after_one_are_read_with_it(self, source: _Source, ahead: ReadAhead) -> None:
        deals = _deals(400)
        ahead.due(deals)

        found = [await ahead.of(deal) for deal in deals]

        assert [discussion.posts[0]["id"] for discussion in found] == deals
        assert [len(read) for read in source.reads] == [150, 150, 100]

    async def test_texts_asked_for_at_the_same_time_wait_for_one_reading(self, source: _Source, ahead: ReadAhead) -> None:
        deals = _deals(10)
        ahead.due(deals)

        await asyncio.gather(*(ahead.of(deal) for deal in deals))

        assert source.reads == [deals]

    async def test_a_record_no_sync_wrote_is_read_by_itself(self, source: _Source, ahead: ReadAhead) -> None:
        """Somebody opened it, or another process wrote the records."""
        ahead.due(_deals(10))

        await ahead.of(CASE)

        assert source.reads == [[CASE]]

    async def test_a_second_text_of_the_same_record_is_read_again(self, source: _Source, ahead: ReadAhead) -> None:
        ahead.due([DEAL])
        await ahead.of(DEAL)

        assert _reading(await ahead.of(DEAL)) == 2

    async def test_one_that_is_written_again_is_not_given_what_was_read_before(self, source: _Source, ahead: ReadAhead) -> None:
        first, second = _deals(2)
        ahead.due([first, second])
        await ahead.of(first)

        ahead.due([second])

        assert _reading(await ahead.of(second)) == 2

    async def test_nor_what_was_being_read_meanwhile(self, source: _Source, ahead: ReadAhead) -> None:
        first, second = _deals(2)
        ahead.due([first, second])
        source.during = lambda: ahead.due([first, second])

        await ahead.of(first)

        assert _reading(await ahead.of(second)) == 2
        assert source.reads[1] == [second], "the first is due again as well, and was written before it"
        assert _reading(await ahead.of(first)) == 3

    async def test_one_that_is_written_again_while_it_is_read_brings_the_others_once_more(self, source: _Source, ahead: ReadAhead) -> None:
        deals = _deals(2)
        ahead.due(deals)
        source.during = lambda: ahead.due(deals)

        for _ in range(2):
            await ahead.of(deals[0])

        assert source.reads == [deals, deals]

    async def test_what_was_read_long_ago_is_read_again(
        self, source: _Source, ahead: ReadAhead, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        now = 1_000.0
        monkeypatch.setattr(discussions.time, "monotonic", lambda: now)
        first, second, third = _deals(3)
        ahead.due([first, second, third])
        await ahead.of(first)

        now += 14 * 60
        assert _reading(await ahead.of(second)) == 1
        now += 2 * 60
        assert _reading(await ahead.of(third)) == 2

    async def test_a_reading_that_fails_is_tried_again(self, source: _Source, ahead: ReadAhead) -> None:
        """An outage. Nothing is wrong with the others, so they are read together once it is over."""
        deals = _deals(3)
        ahead.due(deals)
        source.fails = dict.fromkeys(deals, ConnectionError("away"))
        with pytest.raises(ConnectionError):
            await ahead.of(deals[0])
        source.reads.clear()

        source.fails = {}
        found = [_reading(await ahead.of(deal)) for deal in deals]

        assert found == [1, 1, 1]
        assert source.reads == [deals]

    @pytest.mark.parametrize("asked_for", [0, 7, 19], ids=["first", "itself", "last"])
    async def test_one_that_cannot_be_read_holds_up_no_other(self, source: _Source, ahead: ReadAhead, asked_for: int) -> None:
        """Salesforce answers 500 about it each time."""
        deals = _deals(20)
        ahead.due(deals)
        source.fails = {deals[7]: HTTPException(status_code=500, detail="no")}
        failed = []

        for deal in [deals[asked_for], *deals]:
            try:
                assert (await ahead.of(deal)).posts[0]["id"] == deal
            except HTTPException:
                failed.append(deal)

        assert set(failed) == {deals[7]}
        assert len([reads for reads in source.reads if deals[7] in reads and len(reads) > 1]) <= 2, "a slow failure is not repeated"

    async def test_those_written_after_it_are_read_together_as_before(self, source: _Source, ahead: ReadAhead) -> None:
        deals = _deals(400)
        ahead.due(deals)
        source.fails = {deals[0]: HTTPException(status_code=500, detail="no")}

        with pytest.raises(HTTPException):
            await ahead.of(deals[0])
        for deal in deals[1:]:
            await ahead.of(deal)

        assert [len(read) for read in source.reads] == [150, 1, 150, 150, 99]

    @pytest.mark.parametrize("status", [401, 403, 409, 429])
    async def test_one_that_nobody_may_read_now_is_asked_about_once(self, source: _Source, ahead: ReadAhead, status: int) -> None:
        """The sign-in or the allowance is why, and a second question would cost the same."""
        deals = _deals(20)
        ahead.due(deals)
        source.fails = {deals[7]: HTTPException(status_code=status, detail="no")}

        with pytest.raises(HTTPException):
            await ahead.of(deals[0])

        assert source.reads == [deals]

    async def test_a_record_nobody_asks_for_holds_up_none(self, source: _Source, ahead: ReadAhead) -> None:
        """As where people choose by hand what is indexed."""
        deals = _deals(500)
        ahead.due(deals)

        await ahead.of(deals[300])

        assert source.reads == [deals[300:450]]

    async def test_those_that_did_not_come_with_it_are_read_later(self, ahead: ReadAhead, source: _Source) -> None:
        source.at_once = 2
        deals = _deals(4)
        ahead.due(deals)

        for deal in deals:
            assert (await ahead.of(deal)).posts[0]["id"] == deal

        assert source.reads == [deals, deals[2:]]

    async def test_what_is_read_already_is_not_read_with_the_next(self, source: _Source, ahead: ReadAhead) -> None:
        deals = _deals(4)
        ahead.due(deals)

        for deal in (deals[2], deals[0]):
            await ahead.of(deal)

        assert source.reads == [deals[2:], deals[:2]]

    async def test_those_written_beyond_what_is_noted_are_read_by_themselves(
        self, source: _Source, ahead: ReadAhead, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(discussions, "_DUE_AT_MOST", 2)
        deals = _deals(4)
        ahead.due(deals)

        for deal in deals:
            await ahead.of(deal)

        assert source.reads == [deals[:2], [deals[2]], [deals[3]]]

    async def test_only_deals_and_cases_are_read_ahead(self, source: _Source, ahead: ReadAhead) -> None:
        ahead.due([DEAL, TASK, "a folder", CASE])

        await ahead.of(DEAL)

        assert source.reads == [[DEAL, CASE]]

    async def test_memory_holds_a_few_hundred_at_most(self, source: _Source, ahead: ReadAhead) -> None:
        """Each text asked for here is far from the one before."""
        deals = _deals(3_000)
        ahead.due(deals)

        for deal in deals[::150]:
            await ahead.of(deal)

        assert len(ahead._ahead) == 600


FEED_ITEM = {
    "fields": [{"name": n} for n in (
        "Id", "ParentId", "Type", "Title", "Body", "IsRichText", "LinkUrl", "RelatedRecordId", "Visibility", "Status", "CreatedDate",
        "CreatedById")] + [{"name": "CreatedById", "relationshipName": "CreatedBy"}],
    "childRelationships": [{"relationshipName": "FeedTrackedChanges"}, {"relationshipName": "FeedAttachments"}],
}


class _Queries:
    """Answers a query with the rows of its object whose named field holds one of the ids."""

    def __init__(self, **rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.asked: list[str] = []
        self.described: dict[str, dict[str, Any] | None] = {"FeedItem": FEED_ITEM, "FeedComment": {"fields": []}, "Task": {"fields": []}}

    async def pages(self, soql: str, _every: bool) -> AsyncIterator[list[dict[str, Any]]]:
        self.asked.append(soql)
        sobject, field, ids = re.search(r" FROM (\w+) WHERE (\w+) IN \(([^)]*)\)", soql).groups()
        found = [row for row in self.rows.get(sobject, []) if f"'{row[field]}'" in ids]
        for start in range(0, len(found) or 1, 2_000):
            yield found[start:start + 2_000]

    async def describe(self, sobject: str) -> dict[str, Any] | None:
        return self.described[sobject]

    def reader(self) -> DiscussionReader:
        return DiscussionReader(self.pages, self.describe, "59.0")


def _post(record: str, number: int = 1, **fields: object) -> dict[str, Any]:
    return {"Id": f"0D5{number:012}AAA", "ParentId": record, "Type": "TextPost", "Body": "Hello", "Status": "Published", **fields}


class TestOneReading:
    async def test_busy_records_are_read_in_smaller_lots(self) -> None:
        deals = _deals(100)
        queries = _Queries(FeedItem=[_post(deal, n * 100 + i) for n, deal in enumerate(deals) for i in range(70)])

        found = await queries.reader().read(deals)

        assert list(found) == deals[:25], "7,000 posts are too many at once"
        assert [len(found[deal].posts) for deal in found] == [70] * 25

    async def test_a_record_with_more_than_that_is_read_alone_and_whole(self) -> None:
        queries = _Queries(FeedItem=[_post(DEAL, n) for n in range(6_000)])

        found = await queries.reader().read([DEAL, CASE])

        assert list(found) == [DEAL]
        assert len(found[DEAL].posts) == 6_000

    async def test_no_query_is_longer_than_salesforce_takes(self) -> None:
        """A post for each of many tasks: their ids are named in the next query."""
        calls = [{"Id": f"00T{n:012}AAA", "WhatId": DEAL, "Subject": "Call"} for n in range(2_000)]
        queries = _Queries(Task=calls, FeedItem=[_post(c["Id"], n, Type="CallLogPost") for n, c in enumerate(calls)])

        found = await queries.reader().read([DEAL])

        assert len(found[DEAL].posts) == 2_000
        assert max(query_bytes(q) for q in queries.asked) <= MAX_QUERY_BYTES

    async def test_a_call_that_names_no_task_sends_its_record_to_chatter(self) -> None:
        """What was said in the call is on the task alone."""
        queries = _Queries(FeedItem=[_post(DEAL, 1), _post(DEAL, 2, Type="CallLogPost"), _post(CASE, 3)])

        found = await queries.reader().read([DEAL, CASE])

        assert found[DEAL].posts is None
        assert [post["id"] for post in found[CASE].posts] == [_post(CASE, 3)["Id"]]

    async def test_changes_that_cannot_be_queried_send_their_record_to_chatter(self) -> None:
        queries = _Queries(FeedItem=[_post(DEAL, 1, Type="TrackedChange"), _post(CASE, 2)])
        queries.described["FeedItem"] = {**FEED_ITEM, "childRelationships": []}

        found = await queries.reader().read([DEAL, CASE])

        assert found[DEAL].posts is None
        assert len(found[CASE].posts) == 1
        assert not [q for q in queries.asked if "FeedTrackedChanges" in q]

    async def test_another_post_on_a_task_is_not_the_deals(self) -> None:
        """Chatter shows that one on the task alone."""
        queries = _Queries(
            Task=[{"Id": TASK, "WhatId": DEAL, "Subject": "Call"}],
            FeedItem=[_post(TASK, 1, Type="CallLogPost"), _post(TASK, 2, Type="TextPost")])

        [post] = (await queries.reader().read([DEAL]))[DEAL].posts

        assert post["id"] == _post(TASK, 1)["Id"]

    async def test_while_posts_cannot_be_described_chatter_is_asked(self) -> None:
        queries = _Queries(FeedItem=[_post(DEAL)])
        queries.described["FeedItem"] = None

        found = await queries.reader().read([DEAL])

        assert found[DEAL].posts is None
        assert queries.asked == []

    async def test_whether_there_is_chatter_at_all_is_not_guessed(self) -> None:
        """An outage is not the end of it: the text waits, and is not made without its posts."""
        queries = _Queries()
        queries.described["FeedItem"] = {}
        queries.pages = _no_answer

        with pytest.raises(ConnectionError):
            await queries.reader().read([DEAL])


async def _no_answer(_soql: str, _every: bool) -> AsyncIterator[list[dict[str, Any]]]:
    raise ConnectionError("no answer")
    yield []


class TestWhatAPostSays:
    async def _text(self, **fields: object) -> str:
        queries = _Queries(FeedItem=[_post(DEAL, **fields)])
        [post] = (await queries.reader().read([DEAL]))[DEAL].posts
        return post["body"]["text"]

    async def test_a_plain_text_is_not_taken_for_html(self) -> None:
        assert await self._text(Body="a <b> & c\r\nd") == "a &lt;b&gt; &amp; c<br>d"

    async def test_a_rich_text_is_left_as_it_is(self) -> None:
        assert await self._text(Body="<p>a &amp; <b>b</b></p>", IsRichText=True) == "<p>a &amp; <b>b</b></p>"

    async def test_a_link_that_ends_its_address_early_stays_in_it(self) -> None:
        text = await self._text(Type="LinkPost", Body=None, Title='A "price" <list>', LinkUrl='https://example.com/"><script>')
        assert text == ('<p><a href="https://example.com/&quot;&gt;&lt;script&gt;">A &quot;price&quot; &lt;list&gt;</a></p>')

    async def test_a_picture_that_is_gone_leaves_its_description(self) -> None:
        queries = _Queries(FeedItem=[_post(
            DEAL, Body='<p>See <img alt="the plan" src="sfdc://069000000000001"> here</p>', IsRichText=True)])

        [post] = (await queries.reader().read([DEAL]))[DEAL].posts

        assert [segment.get("text") for segment in post["body"]["messageSegments"]] == ["<p>See ", "the plan", " here</p>"]
        assert {segment["type"] for segment in post["body"]["messageSegments"]} == {"Text"}

    async def test_a_picture_from_elsewhere_is_not_ours_to_fetch(self) -> None:
        body = '<p><img src="https://example.com/a.png" alt="x"></p>'
        queries = _Queries(FeedItem=[_post(DEAL, Body=body, IsRichText=True)])

        [post] = (await queries.reader().read([DEAL]))[DEAL].posts

        assert [segment["type"] for segment in post["body"]["messageSegments"]] == ["Text"]
        assert post["body"]["messageSegments"][0]["text"] == body
