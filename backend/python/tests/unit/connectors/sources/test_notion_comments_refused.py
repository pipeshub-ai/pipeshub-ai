"""Notion: a page whose comments are refused (403) keeps the ones it is indexed with, or gets them back.

The real connector runs against an in-memory Notion that answers each person's token for itself, and a store with each
person's grants. A queued page is indexed by streaming it, so ``search`` finds what the stored copy of a page holds, for
the people who hold a grant on it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.notion.connector import (
    NotionConnector,
    _holds_comments,
    _owes_block_comments,
    _with_comments_refused,
)
from app.connectors.sources.notion.per_user import active_connection
from tests.unit.connectors.sources import (
    test_notion_personal_full_sync_coverage as coverage,
)
from tests.unit.connectors.sources.test_notion_per_user_access import _connection
from tests.unit.connectors.sources.test_notion_personal_full_sync_coverage import (
    WORKSPACE,
    FakeNotion,
    FakeStore,
    FakeSyncPoints,
    _Response,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.models.entities import Record
    from app.models.permission import Permission

_MOD = "app.connectors.sources.notion.connector"
COMPLETED = ProgressStatus.COMPLETED.value
PAGE = "zz-page"  # last in the rotation of the comment check
SAID = "the budget is approved"


class PeopleNotion(FakeNotion):
    """``sees``: the pages each person's token lists. ``no_comments``: whose token may not read comments. The connector's
    own credential sees every page and comment, so anything read with it would show."""

    def __init__(self) -> None:
        super().__init__()
        self.sees: dict[str, set[str]] = {}
        self.no_comments: set[str] = set()
        self.comment_status: dict[str, int] = {}
        self.refused_blocks: set[str] = set()
        self.comment_calls: list[tuple[str, str]] = []

    def say(self, block_id: str, comment_id: str, text: str) -> None:
        self.comments.setdefault(block_id, []).append({
            "object": "comment", "id": comment_id, "discussion_id": f"d-{comment_id}", "created_by": {"id": "n-x"},
            "created_time": "2026-01-01T10:00:00.000Z", "last_edited_time": "2026-01-01T10:00:00.000Z",
            "rich_text": [{"type": "text", "plain_text": text, "text": {"content": text}, "annotations": {}}],
        })

    def paragraph(self, page_id: str, text: str) -> None:
        self.blocks[page_id].append({
            "object": "block", "id": f"b-{page_id}", "type": "paragraph", "has_children": False,
            "paragraph": {"rich_text": [{"type": "text", "plain_text": text, "text": {"content": text}, "annotations": {}}]},
        })

    @staticmethod
    def _who() -> str:
        connection = active_connection()
        return connection.user_id if connection else "connector"

    def _hidden(self, page_id: str) -> bool:
        who = self._who()
        return who != "connector" and page_id not in self.sees.get(who, set())

    async def search(self, request_body: dict[str, Any]) -> _Response:
        answer = (await super().search(request_body)).data.json()
        return _Response({**answer, "results": [o for o in answer["results"] if not self._hidden(o["id"])]})

    async def retrieve_page(self, page_id: str) -> _Response:
        return _Response(None, 404) if self._hidden(page_id) else await super().retrieve_page(page_id)

    async def retrieve_block_children(self, block_id: str, start_cursor: str | None = None, page_size: int = 100) -> _Response:
        return _Response(None, 404) if self._hidden(block_id) else await super().retrieve_block_children(block_id)

    async def retrieve_comments(self, block_id: str, start_cursor: str | None = None, page_size: int = 100) -> _Response:
        who = self._who()
        self.comment_calls.append((who, block_id))
        if who in self.no_comments or block_id in self.refused_blocks:
            return _Response({"object": "error", "code": "restricted_resource"}, 403)
        if who in self.comment_status:
            return _Response({"object": "error"}, self.comment_status[who])
        if self._hidden(block_id.removeprefix("b-")):
            return _Response({"object": "error", "code": "object_not_found"}, 404)
        return await super().retrieve_comments(block_id)


class PeopleStore(FakeStore):
    """Grants per person, a queue of pages to index, and the text each page's copy holds."""

    def __init__(self, people: list[str]) -> None:
        super().__init__()
        self.people = {p: SimpleNamespace(id=f"node-{p}", user_id=p, email=f"{p}@example.com", full_name=p, is_active=True) for p in people}
        self.grants: dict[str, set[str]] = {}
        self.queue: list[str] = []
        self.copies: dict[str, str] = {}
        for name in ("unlink_authenticator", "withdraw_user_from_connector", "withdraw_app_user_access", "drop_indexed_copies"):
            setattr(self, name, AsyncMock())

    async def get_record_by_external_id(self, connector_id: str, external_record_id: str, **_: object) -> Record | None:
        # As the store does: a copy, which a later write does not change.
        stored = self.records.get(external_record_id)
        return stored.model_copy() if stored is not None else None

    async def get_user_by_user_id(self, user_id: str, **_: object) -> object:
        return self.people.get(user_id)

    async def get_all_app_users(self, _connector_id: str) -> list[object]:
        return []

    async def skips_permission_writes(self, _connector_id: str) -> bool:
        return False

    async def get_users_with_permission_to_node(self, node_id: str, _collection: str, **_: object) -> list[object]:
        return [p for p in self.people.values() if p.email in self.grants.get(node_id, set())]

    async def get_user_granted_records(self, _connector_id: str, node: str) -> list[dict[str, str]]:
        email = next(p.email for p in self.people.values() if p.id == node)
        return [{"id": r.id, "externalRecordId": ext} for ext, r in self.records.items() if email in self.grants.get(r.id, set())]

    async def add_permission_to_record(self, record: Record, permissions: list[Permission]) -> None:
        self.grants.setdefault(record.id, set()).update(p.email for p in permissions)

    async def remove_user_grants(self, _connector_id: str, node: str, record_ids: list[str]) -> None:
        email = next(p.email for p in self.people.values() if p.id == node)
        for record_id in record_ids:
            self.grants.get(record_id, set()).discard(email)

    async def on_new_records(self, rows: list[tuple[Record, list[Permission]]]) -> None:
        new = [r.external_record_id for r, _ in rows if r.external_record_id not in self.records]
        await super().on_new_records(rows)
        for record, permissions in rows:
            await self.add_permission_to_record(record, permissions)
        self._enqueue(new)

    async def on_record_content_update(self, record: Record, permissions: list[Permission] | None = None) -> None:
        await super().on_record_content_update(record)
        await self.add_permission_to_record(record, permissions or [])
        self._enqueue([record.external_record_id])

    async def reindex_existing_records(self, records: list[Record], **_: object) -> list[str]:
        self._enqueue([r.external_record_id for r in records])
        return [r.id for r in records]

    async def queue_waiting_records(self, records: list[Record], _connector_id: str, **_: object) -> None:
        self._enqueue([r.external_record_id for r in records if r.indexing_status == ProgressStatus.NOT_STARTED.value])

    def _enqueue(self, external_ids: list[str]) -> None:
        for ext in external_ids:
            self.records[ext].indexing_status = ProgressStatus.QUEUED.value
            self.queue.append(ext)


class World:
    def __init__(self, *people: str, pages: int = 0) -> None:
        self.notion = PeopleNotion()
        self.store = PeopleStore(list(people))
        for page_id in (PAGE, *(f"p{i:02d}" for i in range(pages))):
            self.notion.page(page_id)
            self.notion.paragraph(page_id, f"text of {page_id}")
        self.notion.say(f"b-{PAGE}", "c1", SAID)
        self.connections = [_connection(p, email=f"{p}@example.com", token=f"tok-{p}") for p in people]
        for person in people:
            self.notion.sees[person] = set(self.notion.pages)
        self.conn = self._connector()

    def _connector(self) -> NotionConnector:
        provider = MagicMock()
        provider.compare_and_set_record_revisions = self.store.compare_and_set_record_revisions

        @asynccontextmanager
        async def transaction() -> AsyncIterator[MagicMock]:
            yield MagicMock(get_record_group_by_external_id=AsyncMock(return_value=None))

        provider.transaction = transaction
        conn = NotionConnector(
            logger=logging.getLogger("notion-comments"), data_entities_processor=self.store, data_store_provider=provider,
            config_service=AsyncMock(), connector_id="notion-1", scope="team", created_by="admin",
        )
        assert conn.connector_name == Connectors.NOTION
        conn.notion_client = conn.data_source = MagicMock()
        conn.workspace_id = WORKSPACE
        conn.pages_sync_point = FakeSyncPoints()
        conn.notify = AsyncMock()

        async def per_person() -> bool:
            conn._per_user = True
            return True

        conn._load_access_mode = per_person
        conn._get_fresh_datasource = AsyncMock(return_value=self.notion)
        for name in ("_assert_required_capabilities", "_ensure_workspace_from_bot", "_prepare_per_user_workspace",
                     "_load_bot_user_ids", "_save_member_list", "_send_due_reminders", "drop_authenticator_link_if_listed"):
            setattr(conn, name, AsyncMock())
        for name in ("_connect_through_connector_sign_in", "_update_connection", "_still_connected"):
            setattr(conn, name, AsyncMock(return_value=True))
        return conn

    @asynccontextmanager
    async def _connected(self) -> AsyncIterator[None]:
        with patch(f"{_MOD}.list_connections", AsyncMock(return_value=self.connections)), \
                patch(f"{_MOD}.load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection()))), \
                patch(f"{_MOD}.NotionBlockParser._resolve_user_name", AsyncMock(return_value="Somebody"), create=True):
            yield

    async def sync(self, *, full: bool = False, index: bool = True) -> list[str]:
        """One sync, then the indexing of what it queued. Returns the pages it queued."""
        if full:
            self.conn.pages_sync_point.points.clear()
        for point in self.conn.pages_sync_point.points.values():
            if point.get("at"):
                point["at"] -= 60 * 60 * 1000  # an hour passes between two syncs: the budget for owed pages grows with it
        async with self._connected():
            await self.conn._run_sync_once()
        queued = list(self.store.queue)
        if index:
            await self.index()
        return queued

    async def index(self) -> None:
        """What the indexing service does with its queue: stream each page and replace its copy."""
        queue, self.store.queue[:] = list(dict.fromkeys(self.store.queue)), []
        for ext in queue:
            record = self.store.records[ext]
            try:
                async with self._connected():
                    response = await self.conn.stream_record(record.model_copy())
                    body = b"".join([chunk async for chunk in response.body_iterator])
            except HTTPException:
                self.store.records[ext].indexing_status = ProgressStatus.FAILED.value
                continue
            self.store.copies[ext] = json.dumps(json.loads(body))
            self.store.records[ext].indexing_status = COMPLETED

    async def reindex(self, page_id: str = PAGE) -> None:
        async with self._connected():
            await self.conn.reindex_records([self.store.records[page_id]])
        await self.index()

    def search(self, person: str, words: str) -> list[str]:
        email = f"{person}@example.com"
        return [ext for ext, text in self.store.copies.items()
                if words in text and ext in self.store.records and email in self.store.grants.get(self.store.records[ext].id, set())]


async def _indexed_world(*people: str, pages: int = 40) -> World:
    """Every page is stored and indexed with its comments, and the rotation is past its first slice."""
    world = World(*people, pages=pages)
    await world.sync()
    assert all(world.search(p, SAID) == [PAGE] for p in people)
    assert await world.sync() == []
    return world


@pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
async def test_comments_come_back_with_the_first_sync_that_may_read_them(full: bool) -> None:
    world = await _indexed_world("ann")
    world.notion.no_comments.add("ann")
    await world.reindex()
    assert world.search("ann", f"text of {PAGE}") == [PAGE]
    assert world.search("ann", SAID) == [], "nobody may read them now"

    assert await world.sync(full=full) == [], "still refused: not indexed again every sync"
    world.notion.no_comments.clear()

    assert PAGE in await world.sync(full=full)
    assert world.search("ann", SAID) == [PAGE]
    assert await world.sync(full=full) == [], "once"


@pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
async def test_a_comment_deleted_meanwhile_does_not_come_back(full: bool) -> None:
    world = await _indexed_world("ann")
    world.notion.say(f"b-{PAGE}", "c2", "a second remark")
    world.notion.no_comments.add("ann")
    await world.reindex()
    del world.notion.comments[f"b-{PAGE}"][0]
    world.notion.no_comments.clear()

    await world.sync(full=full)

    assert world.search("ann", SAID) == []
    assert world.search("ann", "a second remark") == [PAGE]


async def test_the_last_comment_deleted_meanwhile_leaves_the_page_without_any() -> None:
    world = await _indexed_world("ann")
    world.notion.no_comments.add("ann")
    await world.reindex()
    world.notion.comments.clear()
    world.notion.no_comments.clear()
    await world.sync()
    assert world.search("ann", SAID) == []
    assert await world.sync() == []


@pytest.mark.parametrize("status", [ProgressStatus.FAILED, ProgressStatus.PAUSED])
async def test_a_page_indexed_again_after_a_failure_or_a_pause_gets_its_comments_back(status: ProgressStatus) -> None:
    """Neither goes through ``reindex_records``: the indexing service sends the stored page again by itself."""
    world = await _indexed_world("ann")
    world.store.records[PAGE].indexing_status = status.value
    world.notion.no_comments.add("ann")
    world.store.queue.append(PAGE)
    await world.index()
    assert world.search("ann", SAID) == []

    world.notion.no_comments.clear()
    await world.sync()

    assert world.search("ann", SAID) == [PAGE]


@pytest.mark.parametrize("status", [ProgressStatus.FAILED, ProgressStatus.PAUSED])
async def test_a_page_still_failed_or_paused_gets_its_comments_once_they_may_be_read(status: ProgressStatus) -> None:
    world = await _indexed_world("ann")
    world.notion.no_comments.add("ann")
    await world.reindex()
    world.store.records[PAGE].indexing_status = status.value

    world.notion.no_comments.clear()
    await world.sync()

    assert world.search("ann", SAID) == [PAGE]


async def test_another_reader_of_the_page_is_asked_at_once() -> None:
    world = await _indexed_world("ann", "bob")
    world.store.people["eve"] = SimpleNamespace(id="node-eve", user_id="eve", email="eve@example.com", full_name="eve", is_active=True)
    world.connections.append(_connection("eve", email="eve@example.com", token="tok-eve"))
    world.notion.sees["eve"] = {"p00"}
    await world.sync()
    world.notion.no_comments.add("ann")

    await world.reindex()

    assert world.search("bob", SAID) == [PAGE], "no sync needed: bob may read them"
    assert world.search("eve", "text of") == ["p00"]
    assert world.search("eve", SAID) == [], "eve cannot open the page"


async def test_only_people_who_hold_the_page_are_asked_for_its_comments() -> None:
    """Somebody who cannot open the page, and the connector's own credential, could read comments ann may not."""
    world = await _indexed_world("ann", "bob")
    world.notion.sees["bob"].discard(PAGE)
    await world.sync()
    world.notion.no_comments.add("ann")
    world.notion.comment_calls.clear()

    await world.reindex()

    assert {who for who, _ in world.notion.comment_calls} == {"ann"}
    assert world.search("ann", SAID) == world.search("bob", SAID) == []


async def test_somebody_who_lost_the_page_since_the_last_sync_gives_no_comments() -> None:
    world = await _indexed_world("ann", "bob")
    world.notion.no_comments.add("ann")
    world.notion.sees["bob"].discard(PAGE)  # no sync yet: the grant is still there, Notion answers 404

    await world.reindex()
    assert world.search("ann", SAID) == []

    world.notion.no_comments.clear()
    await world.sync()
    assert world.search("ann", SAID) == [PAGE]
    assert world.search("bob", SAID) == []


@pytest.mark.parametrize("status", [401, 500])
async def test_another_reader_who_cannot_be_asked_does_not_stop_the_page(status: int) -> None:
    world = await _indexed_world("ann", "bob")
    world.notion.no_comments.add("ann")
    world.notion.comment_status["bob"] = status

    await world.reindex()
    assert world.store.records[PAGE].indexing_status == COMPLETED
    assert world.search("ann", f"text of {PAGE}") == [PAGE]

    world.notion.comment_status.clear()
    await world.sync()
    assert world.search("bob", SAID) == [PAGE]


async def test_a_page_whose_missing_comments_cannot_be_noted_is_tried_again() -> None:
    world = await _indexed_world("ann")
    world.notion.no_comments.add("ann")
    with patch.object(world.conn.data_store_provider, "compare_and_set_record_revisions", AsyncMock(side_effect=ConnectionError("graph"))):
        await world.reindex()
    assert world.store.records[PAGE].indexing_status == ProgressStatus.FAILED.value
    assert world.search("ann", SAID) == [PAGE], "the copy before stays"


@pytest.mark.parametrize("moves", [1, 9], ids=["once", "every_time"])
async def test_a_revision_stored_while_the_page_is_read_is_marked_too(moves: int) -> None:
    world = await _indexed_world("ann")
    world.notion.no_comments.add("ann")
    write, left = world.store.compare_and_set_record_revisions, [moves]

    async def raced(rows: list) -> list[str]:
        if left[0]:
            left[0] -= 1
            page = world.store.records[PAGE]
            page.external_revision_id = f"{page.external_revision_id.split('|comments:')[0]}|comments:other{left[0]}"
        return await write(rows)

    with patch.object(world.conn.data_store_provider, "compare_and_set_record_revisions", raced):
        await world.reindex()
    if moves > 1:
        assert world.store.records[PAGE].indexing_status == ProgressStatus.FAILED.value, "tried again, not left without a word"
        return
    assert world.search("ann", SAID) == []
    world.notion.no_comments.clear()
    await world.sync()
    assert world.search("ann", SAID) == [PAGE]


async def test_row_values_the_owed_pass_could_not_store_are_reported_and_the_sync_goes_on() -> None:
    world = World("ann", pages=3)
    world.conn._owed_request_budget = AsyncMock(return_value=0)
    await world.sync()
    del world.conn._owed_request_budget
    save = world.conn._save_content_records

    async def unstored(rows: list) -> bool:
        await save(rows)
        return False

    with patch.object(world.conn, "_save_content_records", unstored):
        await world.sync()

    assert world.conn.full_sync_coverage().read_failed is True
    assert "row values could not be stored" in world.conn.last_sync_summary["skipped"]
    assert world.search("ann", SAID) == [PAGE]


def _notices(world: World) -> list[str]:
    return [c.kwargs["message"] for c in world.conn.notify.await_args_list if "couldn't read some comments" in c.kwargs["title"]]


@pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
async def test_an_unchanged_page_keeps_the_comments_it_is_indexed_with_while_notion_refuses(full: bool) -> None:
    world = await _indexed_world("ann", pages=3)
    stored = world.store.records[PAGE].external_revision_id
    world.notion.comment_status["ann"] = 403  # the probe of the first page included

    assert await world.sync(full=full) == []

    assert world.store.records[PAGE].external_revision_id == stored
    assert world.search("ann", SAID) == [PAGE]
    (message,) = _notices(world)
    assert "Read comments" in message


@pytest.mark.parametrize("own_refused", [True, False], ids=["its_own_comments", "those_of_a_block"])
async def test_an_owed_page_loses_no_comment_to_a_read_notion_refused_in_part(own_refused: bool) -> None:
    """Indexed with its own comments, its blocks' owed: refused its own, it stays as it is; refused those of one block,
    it is indexed again and gains what Notion did show."""
    world = World("ann", pages=3)
    page, said = "p00", "a remark on a block"  # not the page whose comments the pass asks for first, to try the token
    world.notion.say(page, "c0", "a remark on the page itself")
    world.notion.say(f"b-{page}", "c9", said)
    budget = world.conn._owed_request_budget
    world.conn._owed_request_budget = AsyncMock(return_value=0)
    await world.sync()
    assert world.search("ann", "a remark on the page itself") == [page]
    assert world.search("ann", said) == [], "its blocks' comments are owed"
    world.notion.paragraph(page, "a second paragraph")
    world.notion.blocks[page][-1]["id"] = "b-second"
    world.notion.refused_blocks = {page if own_refused else "b-second"}
    world.conn._owed_request_budget = budget

    for _ in range(2):
        await world.sync()

    assert world.search("ann", "a remark on the page itself") == [page]
    assert world.search("ann", said) == ([] if own_refused else [page])
    world.notion.refused_blocks.clear()
    await world.sync()
    assert world.search("ann", said) == world.search("ann", "a remark on the page itself") == [page]


async def test_a_page_one_person_edited_and_may_not_read_the_comments_of_is_read_as_the_next() -> None:
    world = await _indexed_world("ann", "bob", pages=3)
    world.notion.no_comments.add("ann")
    world.notion.pages[PAGE]["last_edited_time"] = "2026-05-01T10:00:00.000Z"
    world.notion.say(f"b-{PAGE}", "c2", "a second remark")

    await world.sync()

    assert world.search("bob", "a second remark") == [PAGE]
    assert f"b-{PAGE}" in {block for who, block in world.notion.comment_calls if who == "bob"}


async def test_no_notice_when_nobody_was_refused() -> None:
    world = await _indexed_world("ann", "bob", pages=3)
    assert _notices(world) == []


EDITED = "2026-01-01T10:00:00.000Z"


@pytest.mark.parametrize("stored", [
    f"{EDITED}|comments:0123456789abcdef",  # every released version, with comments
    f"{EDITED}|comments:0123456789abcdef|bc:owed",
    f"{EDITED}|view:page1|comments:0123456789abcdef",
])
def test_a_page_indexed_without_its_comments_says_so_and_owes_them(stored: str) -> None:
    marked = _with_comments_refused(stored)
    assert marked == f"{EDITED}{'|view:page1' if 'view:' in stored else ''}|comments:refused|bc:owed"
    assert _owes_block_comments(marked) and not _holds_comments(marked)
    assert _with_comments_refused(marked) == marked


@pytest.mark.parametrize("stored", [None, EDITED, f"{EDITED}|unread", f"{EDITED}|comments:none", f"{EDITED}|comments:refused",
                                    f"{EDITED}|comments:refused|bc:owed", f"{EDITED}|bc:owed"])
def test_only_a_digest_says_that_a_page_is_indexed_with_comments(stored: str | None) -> None:
    assert _holds_comments(stored) is False


@pytest.mark.parametrize("earlier", ["", "|comments:none", "|comments:refused", "|comments:refused|bc:owed", "|bc:owed", "|unread"])
async def test_comments_are_found_whatever_form_the_page_was_stored_in(earlier: str) -> None:
    """A page stored by a version without the newer parts, or by one that wrote them, gets its comments once it is read."""
    world = await _indexed_world("ann", pages=3)
    page = world.store.records[PAGE]
    page.external_revision_id = f"{page.external_revision_id.split('|')[0]}{earlier}"
    world.store.copies[PAGE] = "indexed without comments"
    for _ in range(3):
        await world.sync()
    assert world.search("ann", SAID) == [PAGE]
    assert await world.sync() == []


async def test_what_one_person_may_not_read_costs_the_next_no_more_than_the_budget_for_owed_pages() -> None:
    world = World("ann", "bob", pages=30)
    world.notion.no_comments.add("ann")
    world.conn._owed_request_budget = AsyncMock(return_value=4)

    await world.sync(index=False)

    asked = {block for who, block in world.notion.comment_calls if who == "bob" and block.startswith("b-")}
    assert len(asked) <= 4, "the blocks of the pages new in this run, past the budget, wait for a later one"


async def test_a_full_sync_keeps_the_comment_files_linked_and_still_unlinks_the_rest() -> None:
    notion = coverage._workspace()
    conn, store, before = await coverage._first_sync(notion)
    notion.edit("home")
    notion.failures["comments", "home"] = 403
    notion.blocks["home"].clear()
    del notion.pages["gone-page"]

    unlinked = await coverage._full_sync(conn, store)

    assert conn.full_sync_coverage().complete is True
    assert coverage._removed(store, notion, before, unlinked) == ([], ["blk-home", "gone-page"])
    assert conn.last_sync_summary["commentsUnread"] == 1
    assert [c.kwargs["title"] for c in conn.notify.await_args_list if "comments" in c.kwargs["title"]] != []


async def test_comments_that_are_not_found_are_none_to_read() -> None:
    notion = coverage._workspace()
    conn, store = await coverage._synced_past_t1(notion)
    notion.pages["home"]["last_edited_time"] = coverage.T3
    notion.failures["comments", "home"] = 404

    await coverage._next_sync(conn, store)

    assert [r.external_record_id for r in store.deleted] == ["ca_c-home_home.pdf"]
    assert conn.full_sync_coverage().read_failed is False
    assert not conn._comments_forbidden


NEWER = "2026-05-01T10:00:00.000Z"


@pytest.mark.parametrize("people", [("ann",), ("ann", "bob")], ids=["nobody_reads_comments", "one_of_two_does"])
async def test_a_file_taken_off_a_page_goes_while_its_comments_are_refused(people: tuple[str, ...]) -> None:
    world = World(*people, pages=3)
    world.notion.attachment(PAGE, "a-file")
    for _ in range(2):
        await world.sync()
    assert "a-file" in world.store.records
    world.notion.no_comments.add("ann")
    world.notion.blocks[PAGE] = [b for b in world.notion.blocks[PAGE] if b["id"] != "a-file"]
    world.notion.pages[PAGE]["last_edited_time"] = NEWER

    await world.sync()

    assert "a-file" not in world.store.records


async def test_a_block_whose_comments_are_never_found_does_not_hide_the_others() -> None:
    world = await _indexed_world("ann", pages=3)
    world.notion.paragraph(PAGE, "a second paragraph")
    world.notion.blocks[PAGE][-1]["id"] = "b-second"
    world.notion.attachment(PAGE, "a-file")
    read = world.notion.retrieve_comments

    async def one_is_gone(block_id: str, **kwargs: object) -> _Response:
        if block_id == "b-second":
            return _Response({"object": "error", "code": "object_not_found"}, 404)
        return await read(block_id, **kwargs)

    world.notion.retrieve_comments = one_is_gone
    world.notion.pages[PAGE]["last_edited_time"] = NEWER
    await world.sync()
    world.notion.say(f"b-{PAGE}", "c2", "added later")
    for _ in range(2):
        await world.sync()
    assert world.search("ann", "added later") == [PAGE]
    world.notion.comments[f"b-{PAGE}"] = []
    world.notion.blocks[PAGE] = [b for b in world.notion.blocks[PAGE] if b["id"] != "a-file"]
    for _ in range(2):
        await world.sync()
    assert world.search("ann", SAID) == world.search("ann", "added later") == []
    assert "a-file" not in world.store.records
    assert await world.sync() == []


@pytest.mark.parametrize("edited", [False, True], ids=["unchanged", "edited"])
async def test_comments_one_person_is_told_are_not_there_are_read_as_the_next(edited: bool) -> None:
    """Notion answers 404 for the page's comments to ann every time, though it shows her the page; bob may read them."""
    world = World("ann", "bob", pages=3)
    world.notion.comment_file(PAGE, "cf", "plan.pdf")
    world.notion.comments[PAGE][-1]["created_by"] = {"id": "n-x"}
    for _ in range(2):
        await world.sync()
    world.notion.comment_status["ann"] = 404
    if edited:
        world.notion.pages[PAGE]["last_edited_time"] = NEWER
        world.notion.say(f"b-{PAGE}", "c2", "added with the edit")

    queued = [(await world.sync()).count(PAGE) for _ in range(5)]

    assert world.search("bob", SAID) == world.search("ann", SAID) == [PAGE]
    assert world.search("bob", "added with the edit") == ([PAGE] if edited else [])
    assert any("plan.pdf" in ext for ext in world.store.records)
    assert queued[1:] == [0, 0, 0, 0] and queued[0] <= (2 if edited else 0), "not indexed again at every sync"
    await world.reindex()
    assert world.search("bob", SAID) == [PAGE], "indexing asks bob too"


@pytest.mark.parametrize("refused_block", [PAGE, f"b-{PAGE}"], ids=["the_pages_own", "one_block"])
@pytest.mark.parametrize("edited", [True, False], ids=["edited", "reindexed"])
async def test_a_page_one_person_is_told_404_and_the_next_403_settles(edited: bool, refused_block: str) -> None:
    world = World("ann", "bob", pages=3)
    world.notion.say(PAGE, "own", "own remark")
    for _ in range(2):
        await world.sync()
    world.notion.comment_status["ann"] = 404
    read = world.notion.retrieve_comments

    async def refused_to_bob(block_id: str, **kwargs: object) -> _Response:
        connection = active_connection()
        if connection is not None and connection.user_id == "bob" and block_id == refused_block:
            return _Response({"object": "error", "code": "restricted_resource"}, 403)
        return await read(block_id, **kwargs)

    world.notion.retrieve_comments = refused_to_bob
    if edited:
        world.notion.pages[PAGE]["last_edited_time"] = NEWER
    else:
        await world.reindex()

    queued = [(await world.sync()).count(PAGE) for _ in range(6)]

    assert queued[1:] == [0] * 5, queued
    world.notion.comment_status.clear()
    world.notion.retrieve_comments = read
    for _ in range(2):
        await world.sync()
    assert world.search("bob", SAID) == world.search("bob", "own remark") == [PAGE]


async def test_a_page_whose_comments_nobody_is_shown_any_more_is_not_indexed_at_every_sync() -> None:
    world = await _indexed_world("ann", "bob", pages=3)
    world.notion.comment_status.update(ann=404, bob=404)
    assert [(await world.sync()).count(PAGE) for _ in range(4)] == [0, 0, 0, 0]
    world.notion.comment_status.clear()
    world.notion.comments.clear()
    await world.sync()
    assert world.search("ann", SAID) == []


async def test_a_restart_in_the_owed_pass_keeps_what_was_read_and_saved() -> None:
    world = World("ann", pages=20)
    for i in range(20):
        world.notion.say(f"b-p{i:02d}", f"x{i}", f"remark {i}")
    world.conn._owed_request_budget = AsyncMock(return_value=0)
    await world.sync()
    del world.conn._owed_request_budget
    world.conn._OWED_SAVE_PAGES = 5
    read, asked = world.notion.retrieve_comments, [0]

    async def stopped(block_id: str, **kwargs: object) -> _Response:
        asked[0] += block_id.startswith("b-")
        if asked[0] == 15:
            raise asyncio.CancelledError
        return await read(block_id, **kwargs)

    world.notion.retrieve_comments = stopped
    with pytest.raises(asyncio.CancelledError):
        await world.sync()

    owed = [ext for ext, r in world.store.records.items() if _owes_block_comments(r.external_revision_id)]
    assert len(owed) == 21 - 10, "two batches of five are saved, the four read after them are read again"


async def test_an_edit_without_comments_is_indexed_once_when_one_of_two_may_not_read_comments() -> None:
    world = await _indexed_world("ann", "bob", pages=3)
    world.notion.no_comments.add("ann")
    world.notion.pages["p00"]["last_edited_time"] = NEWER
    assert (await world.sync()).count("p00") == 1
    assert world.search("bob", "text of p00") == ["p00"]
    assert world.store.records["p00"].external_revision_id.endswith("|comments:none")


async def test_a_refusal_indexing_stored_meanwhile_is_not_written_over() -> None:
    world = World("ann", pages=3)
    world.notion.say(PAGE, "own", "own remark")
    world.notion.comments[f"b-{PAGE}"] = []
    world.conn._owed_request_budget = AsyncMock(return_value=0)
    await world.sync()
    assert world.search("ann", "own remark") == [PAGE]
    del world.conn._owed_request_budget
    read, done = world.notion.retrieve_comments, []

    async def raced(block_id: str, **kwargs: object) -> _Response:
        answer = await read(block_id, **kwargs)
        if block_id == f"b-{PAGE}" and not done:
            done.append(1)  # while the owed pass reads, indexing streams the page and is refused
            world.notion.no_comments.add("ann")
            world.store.queue.append(PAGE)
            await world.index()
            assert "comments:refused" in world.store.records[PAGE].external_revision_id
            world.notion.no_comments.clear()
        return answer

    world.notion.retrieve_comments = raced
    for _ in range(3):
        await world.sync()
    assert done
    assert world.search("ann", "own remark") == [PAGE]
