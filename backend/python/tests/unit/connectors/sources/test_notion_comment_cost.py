"""What Notion's comments cost a sync and a stream, counted on a fake Notion the real connector talks to.

Notion has no way to find which blocks carry comments (no block field, and list-comments takes one block or page id),
so reading a page's inline comments costs one request per block. These pin where that cost is paid, and that a
comment left unread never reads as "no comments".
"""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest

from app.connectors.sources.notion.connector import _owes_block_comments
from app.models.entities import RecordType
from tests.unit.connectors.sources.test_notion_row_properties import _connector

if TYPE_CHECKING:
    from app.connectors.sources.notion.connector import NotionConnector

_EDITED = "2026-01-02T03:04:00.000Z"
_PAGE = "page-1"


def _text(value: str) -> list[dict]:
    return [{"type": "text", "plain_text": value, "text": {"content": value, "link": None}, "href": None,
             "annotations": {"bold": False, "italic": False, "strikethrough": False, "underline": False,
                             "code": False, "color": "default"}}]


def _block(block_id: str, text: str) -> dict:
    return {"object": "block", "id": block_id, "type": "paragraph", "has_children": False,
            "created_time": _EDITED, "last_edited_time": _EDITED, "in_trash": False,
            "parent": {"type": "page_id", "page_id": _PAGE}, "paragraph": {"rich_text": _text(text), "color": "default"}}


def _comment(comment_id: str, parent: str, text: str) -> dict:
    kind = "page_id" if parent == _PAGE else "block_id"
    return {"object": "comment", "id": comment_id, "discussion_id": f"d-{comment_id}", "parent": {"type": kind, kind: parent},
            "created_time": _EDITED, "last_edited_time": _EDITED, "created_by": {"object": "user", "id": "u1"},
            "rich_text": _text(text), "attachments": []}


class _Notion:
    """One page of ``blocks`` paragraphs; ``comments`` maps a page or block id to the comments on it."""

    def __init__(self, blocks: int = 10, comments: dict[str, list[str]] | None = None) -> None:
        self.blocks = [_block(f"b{i}", f"paragraph {i}") for i in range(blocks)]
        self.comments = {parent: [_comment(f"c-{parent}-{n}", parent, t) for n, t in enumerate(texts)]
                         for parent, texts in (comments or {}).items()}
        self.requests: Counter = Counter()
        self.page = _page()
        # page or block id -> the status Notion answers its comments with instead
        self.comment_status: dict[str, int] = {}

    def answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.removeprefix("/v1/").split("/")
        listing = {"object": "list", "has_more": False, "next_cursor": None}
        if parts[0] == "blocks" and parts[-1] == "children":
            self.requests["children"] += 1
            return httpx.Response(200, json={**listing, "results": self.blocks if parts[1] == _PAGE else []})
        if parts[0] == "comments":
            self.requests["comments"] += 1
            if (status := self.comment_status.get(request.url.params["block_id"])) is not None:
                code = {403: "restricted_resource", 404: "object_not_found"}.get(status, "internal_server_error")
                return httpx.Response(status, json={"object": "error", "status": status, "code": code})
            return httpx.Response(200, json={**listing, "results": self.comments.get(request.url.params["block_id"], [])})
        if parts[0] == "pages" and len(parts) == 2:
            self.requests["page"] += 1
            return httpx.Response(200, json=self.page)
        self.requests[parts[0]] += 1
        return httpx.Response(200, json={**listing, "results": []})


def _page() -> dict:
    return {"object": "page", "id": _PAGE, "last_edited_time": _EDITED, "created_time": _EDITED,
            "url": f"https://notion.so/{_PAGE}", "parent": {"type": "workspace", "workspace": True}, "properties": {}}


def _stored(revision: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        id="r-1", external_record_id=_PAGE, record_type=RecordType.WEBPAGE, record_name="Plan",
        external_revision_id=revision, weburl=f"https://notion.so/{_PAGE}", is_placeholder=False,
        parent_external_record_id=None, parent_record_type=None, indexing_status=None, record_group_id=None,
    )


def _workspace(notion: _Notion) -> NotionConnector:
    connector = _connector(notion, per_user=False)  # type: ignore[arg-type]

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    connector._resolve_child_reference_blocks = nothing
    return connector


async def _sync(connector: NotionConnector) -> str:
    rows = await connector._records_for_search_object(_page(), "page")
    return rows[0][0].external_revision_id


async def _sync_edited(connector: NotionConnector) -> str:
    """The sync of a page read in full before and edited since."""
    connector.data_entities_processor.get_record_by_external_id.return_value = SimpleNamespace(
        **{**vars(_stored("2025-12-01T00:00:00.000Z")), "parent_external_record_id": None})
    return await _sync(connector)


async def _stream(connector: NotionConnector, revision: str | None) -> str:
    """The streamed page as text: its blocks and block groups, comments included."""
    response = await connector._stream_record_once(_stored(revision))
    body = b"".join([chunk async for chunk in response.body_iterator])
    return json.dumps(json.loads(body))


# ---- the stream ------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_page_read_with_no_comments_streams_without_one_comments_call() -> None:
    notion = _Notion(blocks=10)
    connector = _workspace(notion)
    revision = await _sync_edited(connector)
    assert notion.requests["comments"] == 11  # the sync's full read: the page and each of its 10 blocks
    connector._sync_comments.clear()  # indexed after the next sync began, or after a restart
    notion.requests.clear()
    await _stream(connector, revision)
    assert notion.requests["comments"] == 0


@pytest.mark.asyncio
async def test_a_commented_page_the_cache_lost_streams_its_comments_again() -> None:
    notion = _Notion(blocks=10, comments={"b3": ["fix the date"]})
    connector = _workspace(notion)
    revision = await _sync_edited(connector)
    connector._sync_comments.clear()  # indexed after a restart
    notion.requests.clear()
    assert "fix the date" in await _stream(connector, revision)
    assert notion.requests["comments"] == 11


@pytest.mark.asyncio
async def test_a_commented_page_streams_from_the_syncs_cache() -> None:
    notion = _Notion(blocks=10, comments={"b3": ["fix the date"]})
    connector = _workspace(notion)
    revision = await _sync_edited(connector)
    assert set(connector._sync_comments) == {_PAGE}
    notion.requests.clear()
    assert "fix the date" in await _stream(connector, revision)
    assert notion.requests["comments"] == 0


@pytest.mark.asyncio
async def test_a_page_with_no_comments_takes_no_cache_slot() -> None:
    connector = _workspace(_Notion(blocks=10))
    await _sync_edited(connector)
    assert connector._sync_comments == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [f"{_EDITED}|unread", None])
async def test_a_page_not_read_in_full_streams_its_comments_live(revision: str | None) -> None:
    notion = _Notion(blocks=4, comments={"b1": ["see the appendix"]})
    connector = _workspace(notion)
    assert "see the appendix" in await _stream(connector, revision)
    assert notion.requests["comments"] == 5


class _Records:
    """Stored revisions, as ``batch_update_nodes`` writes them."""

    def __init__(self, fails: bool = False) -> None:
        self.revisions: dict[str, str] = {}
        self.fails = fails

    async def batch_update_nodes(self, nodes: list[dict], collection: str) -> bool:
        if self.fails:
            raise RuntimeError("store down")
        assert collection == "records"
        self.revisions.update({n["_key"]: n["externalRevisionId"] for n in nodes})
        return True


class _Store:
    """Stored revisions, as ``compare_and_set_record_revisions`` writes them inside a transaction."""

    def __init__(self, revisions: dict[str, str | None], fails: bool = False) -> None:
        self.revisions = revisions
        self.fails = fails

    async def compare_and_set_record_revisions(self, rows: list) -> list[str]:
        if self.fails:
            raise RuntimeError("store down")
        written = [key for key, expected, _ in rows if key in self.revisions and self.revisions[key] == expected]
        self.revisions.update({key: new for key, _, new in rows if key in written})
        return written



def _reindexing(connector: NotionConnector, stored: SimpleNamespace, store: _Store) -> list:
    """The reindex's stand-ins; returns what it queues."""
    queued: list = []
    connector._load_access_mode = _returning(False)
    connector._ensure_workspace_from_bot = _returning(None)
    connector._bot_ids_complete = True
    connector._write_unchanged_row_values = _returning(None)
    connector.data_entities_processor.get_record_by_external_id.return_value = stored
    connector.data_store_provider = store
    connector.data_entities_processor.reindex_existing_records = lambda records: _append(queued, records)
    return queued


async def _retrieve_fails(*_a: object, **_k: object) -> None:
    raise RuntimeError("Notion is down")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["unchanged", "retrieve_failed", "per_user"])
async def test_a_reindex_makes_every_later_stream_read_the_comments(path: str) -> None:
    """A comment added since the sync reaches the index whichever way the reindex queued the page: every stream of it
    (the reindex's, a retry, one after a restart) reads the comments, until a sync reads them all again."""
    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    revision = await _sync_edited(connector)
    assert revision == f"{_EDITED}|comments:none"
    notion.comments = {"b2": [_comment("c-new", "b2", "added since the sync")]}
    stored = SimpleNamespace(**{**vars(_stored(revision)), "parent_external_record_id": None})
    store = _Store({"r-1": revision})
    queued = _reindexing(connector, stored, store)
    if path == "retrieve_failed":
        connector._check_and_fetch_updated_record = _retrieve_fails
    if path == "per_user":
        connector._load_access_mode = _returning(True)
    await connector.reindex_records([stored])
    assert queued == [[stored]]
    assert store.revisions == {"r-1": _EDITED}
    for _ in range(2):
        connector._sync_comments.clear()
        notion.requests.clear()
        assert "added since the sync" in await _stream(connector, store.revisions["r-1"])
        assert notion.requests["comments"] == 5


@pytest.mark.asyncio
async def test_a_reindex_of_an_owed_page_reads_its_block_comments() -> None:
    """Its digest covers the page's own comments only: kept, every stream of it would skip the blocks' comments until
    the owed pass reached it. The mark stays, so that pass still reads them."""
    notion = _Notion(blocks=4, comments={_PAGE: ["on the page"]})
    connector = _workspace(notion)
    revision = await _sync(connector)
    assert revision.startswith(f"{_EDITED}|comments:") and revision.endswith("|bc:owed")
    notion.comments["b2"] = [_comment("c-b2", "b2", "inline since")]
    stored = _known(revision)
    store = _Store({"r-1": revision})
    _reindexing(connector, stored, store)
    await connector.reindex_records([stored])
    assert store.revisions == {"r-1": f"{_EDITED}|bc:owed"}
    connector._sync_comments.clear()
    notion.requests.clear()
    assert "inline since" in await _stream(connector, store.revisions["r-1"])
    assert notion.requests["comments"] == 5


@pytest.mark.asyncio
async def test_a_reindex_keeps_a_revision_a_sync_stored_meanwhile() -> None:
    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    revision = await _sync_edited(connector)
    stored = SimpleNamespace(**{**vars(_stored(revision)), "parent_external_record_id": None})
    store = _Store({"r-1": "2026-03-01T00:00:00.000Z|comments:none"})  # a sync's newer, complete read
    _reindexing(connector, stored, store)
    await connector.reindex_records([stored])
    assert store.revisions == {"r-1": "2026-03-01T00:00:00.000Z|comments:none"}


@pytest.mark.asyncio
async def test_a_reindex_that_cannot_mark_the_comments_says_so_after_queuing() -> None:
    from app.connectors.sources.notion.connector import ReindexIncomplete

    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    revision = await _sync_edited(connector)
    stored = SimpleNamespace(**{**vars(_stored(revision)), "parent_external_record_id": None})
    queued = _reindexing(connector, stored, _Store({"r-1": revision}, fails=True))
    with pytest.raises(ReindexIncomplete):
        await connector.reindex_records([stored])
    assert queued == [[stored]]  # the rest of the reindex still happens


@pytest.mark.asyncio
async def test_a_refused_read_stays_unknown_while_another_read_of_the_page_runs() -> None:
    """A reindex or another person's pass reading the same page clears the connector's refusal set at its start: the
    sync's own read must still store its comments as unknown."""
    notion = _Notion(blocks=4, comments={"b1": ["behind the refusal"]})
    connector = _workspace(notion)
    notion.comment_status["b1"] = 403
    read = connector._fetch_comments_for_blocks

    async def read_then_another_starts(*args: object, **kwargs: object) -> object:
        out = await read(*args, **kwargs)
        connector._comments_refused.clear()
        return out

    connector._fetch_comments_for_blocks = read_then_another_starts
    assert await _sync_edited(connector) == f"{_EDITED}|comments:refused"


@pytest.mark.asyncio
async def test_a_re_check_with_a_refused_read_does_not_count_the_page_read() -> None:
    """Else the rotation moves past it, and its comments stay unknown until the whole rotation comes round."""
    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    notion.comment_status["b1"] = 403
    stored = SimpleNamespace(**{**vars(_stored(f"{_EDITED}|comments:none")), "parent_external_record_id": None})
    connector.data_entities_processor.get_record_by_external_id.return_value = stored
    await connector._records_for_search_object(_page(), "page", recheck_comments=True)
    assert _PAGE in connector._comments_refused


@pytest.mark.asyncio
@pytest.mark.parametrize("recheck", [False, True])
async def test_a_refused_comments_read_removes_no_stored_file(recheck: bool) -> None:
    """The attachments of comments a refused read did not see are not gone."""
    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    notion.comment_status["b1"] = 403
    pruned: list = []
    connector._prune_removed_files = lambda page, current, **_: _append(pruned, page)
    # The re-check reads a page as stored; a sync reads one edited since.
    stored = SimpleNamespace(**{**vars(_stored(_EDITED if recheck else "2025-12-01T00:00:00.000Z")),
                                "parent_external_record_id": None})
    connector.data_entities_processor.get_record_by_external_id.return_value = stored
    await connector._records_for_search_object(_page(), "page", recheck_comments=recheck)
    assert notion.requests["comments"] == 5
    assert pruned == []
    notion.comment_status.clear()
    await connector._records_for_search_object(_page(), "page", recheck_comments=recheck)
    assert pruned == [_PAGE]


def _failing_comments(notion: _Notion, _connector: NotionConnector, status: int, block: str = "b1") -> None:
    notion.comment_status[block] = status


async def _append(into: list, value: object) -> None:
    into.append(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404])
async def test_a_refused_comments_read_stores_the_comments_as_unknown(status: int) -> None:
    """A read Notion refused is not a read that found none: a later stream, whose reader may read them, asks."""
    notion = _Notion(blocks=4, comments={"b1": ["behind the refusal"]})
    connector = _workspace(notion)
    _failing_comments(notion, connector, status)
    revision = await _sync_edited(connector)
    assert revision == (f"{_EDITED}|comments:refused" if status == 403 else _EDITED)  # unknown, never "none"
    assert connector._sync_comments == {}
    notion.comment_status.clear()
    notion.requests.clear()
    assert "behind the refusal" in await _stream(connector, revision)
    assert notion.requests["comments"] == 5


@pytest.mark.asyncio
async def test_a_promoted_placeholder_streams_its_comments_live() -> None:
    """A placeholder promoted by the sweep is saved with its edit time and no comment read."""
    notion = _Notion(blocks=4, comments={"b1": ["kept on the page"]})
    connector = _workspace(notion)
    assert "kept on the page" in await _stream(connector, _EDITED)
    assert notion.requests["comments"] == 5


@pytest.mark.asyncio
async def test_the_re_check_writes_that_a_page_has_none_without_indexing_it_again() -> None:
    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    records = _Records()
    processor = connector.data_entities_processor
    processor.batch_update_nodes = records.batch_update_nodes
    stored = SimpleNamespace(**{**vars(_stored(_EDITED)), "parent_external_record_id": None})
    processor.get_record_by_external_id.return_value = stored
    assert await connector._records_for_search_object(_page(), "page", recheck_comments=True) is None
    assert records.revisions == {"r-1": f"{_EDITED}|comments:none"}


@pytest.mark.asyncio
async def test_a_page_a_reindex_found_changed_is_saved_unread() -> None:
    """A reindex saves the new edit time without a walk: as a full read, its next sync would skip the
    walk and its stream the comments, and comments added with the edit would never be read."""
    notion = _Notion(blocks=4, comments={"b1": ["new with the edit"]})
    notion.page = {**_page(), "last_edited_time": "2026-02-01T00:00:00.000Z"}
    connector = _workspace(notion)
    fresh, _ = await connector._check_and_fetch_updated_record(_stored(_EDITED))
    assert fresh.external_revision_id.endswith("|unread")
    assert "new with the edit" in await _stream(connector, fresh.external_revision_id)


def _returning(value: object) -> object:
    async def answer(*_a: object, **_k: object) -> object:
        return value
    return answer


# ---- a first read owes the blocks' comments ----------------------------------------------------------------------

def _known(revision: str) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(_stored(revision)), "parent_external_record_id": None})


@pytest.mark.asyncio
@pytest.mark.parametrize("blocks", [1, 10, 100])
async def test_a_first_read_costs_the_blocks_walk_and_one_comments_request(blocks: int) -> None:
    notion = _Notion(blocks=blocks, comments={"b0": ["inline note"]})
    connector = _workspace(notion)
    revision = await _sync(connector)
    assert notion.requests == {"children": 1, "comments": 1}
    assert revision == f"{_EDITED}|comments:none|bc:owed"


@pytest.mark.asyncio
async def test_a_first_read_indexes_the_page_and_its_own_comments_and_no_block_comment_yet() -> None:
    notion = _Notion(blocks=10, comments={_PAGE: ["on the page"], "b3": ["inline note"]})
    connector = _workspace(notion)
    revision = await _sync(connector)
    assert revision.startswith(f"{_EDITED}|comments:") and revision.endswith("|bc:owed")
    notion.requests.clear()
    text = await _stream(connector, revision)
    assert "on the page" in text and "paragraph 9" in text and "inline note" not in text
    assert notion.requests["comments"] == 0  # the sync's cache


@pytest.mark.asyncio
@pytest.mark.parametrize(("page_comments", "calls"), [([], 0), (["on the page"], 1)])
async def test_an_owed_page_the_cache_lost_streams_only_its_own_comments(page_comments: list, calls: int) -> None:
    notion = _Notion(blocks=10, comments={_PAGE: page_comments, "b3": ["inline note"]})
    connector = _workspace(notion)
    revision = await _sync(connector)
    connector._sync_comments.clear()
    notion.requests.clear()
    text = await _stream(connector, revision)
    assert notion.requests["comments"] == calls
    assert "inline note" not in text


@pytest.mark.asyncio
async def test_a_page_read_in_full_before_is_read_in_full_when_edited() -> None:
    notion = _Notion(blocks=10, comments={"b3": ["inline note"]})
    connector = _workspace(notion)
    connector.data_entities_processor.get_record_by_external_id.return_value = _known("2025-12-01T00:00:00.000Z")
    revision = await _sync(connector)
    assert notion.requests["comments"] == 11
    assert "|comments:" in revision and "bc:owed" not in revision


@pytest.mark.asyncio
async def test_an_owed_page_edited_again_still_owes_them() -> None:
    notion = _Notion(blocks=10, comments={"b3": ["inline note"]})
    connector = _workspace(notion)
    connector.data_entities_processor.get_record_by_external_id.return_value = _known(
        "2025-12-01T00:00:00.000Z|comments:none|bc:owed")
    revision = await _sync(connector)
    assert notion.requests["comments"] == 1
    assert revision == f"{_EDITED}|comments:none|bc:owed"


@pytest.mark.asyncio
async def test_an_edited_owed_page_whose_comments_a_refusal_left_unknown_is_read_in_full() -> None:
    """A refused re-check kept its mark after reading some blocks' comments, which its stream shows. Its next edit
    reads them again: read without them, the page would store its comments as read and its stream drop them."""
    notion = _Notion(blocks=4, comments={"b1": ["readable note"]})
    connector = _workspace(notion)
    connector.data_entities_processor.get_record_by_external_id.return_value = _known(
        "2025-12-01T00:00:00.000Z|bc:owed")
    revision = await _sync(connector)
    assert notion.requests["comments"] == 5
    assert "bc:owed" not in revision and "|comments:" in revision
    connector._sync_comments.clear()
    assert "readable note" in await _stream(connector, revision)


@pytest.mark.asyncio
async def test_the_re_check_reads_an_owed_pages_block_comments_and_writes_it_complete() -> None:
    notion = _Notion(blocks=10, comments={"b3": ["inline note"]})
    connector = _workspace(notion)
    connector.data_entities_processor.get_record_by_external_id.return_value = _known(f"{_EDITED}|bc:owed")
    rows = await connector._records_for_search_object(_page(), "page", recheck_comments=True)
    revision = rows[0][0].external_revision_id
    assert notion.requests["comments"] == 11
    assert "|comments:" in revision and "bc:owed" not in revision
    notion.requests.clear()
    assert "inline note" in await _stream(connector, revision)


@pytest.mark.asyncio
async def test_a_page_placeholder_owes_them_too() -> None:
    notion = _Notion(blocks=10)
    connector = _workspace(notion)
    connector.data_entities_processor.get_record_by_external_id.return_value = SimpleNamespace(
        **{**vars(_known(None)), "is_placeholder": True})
    assert (await _sync(connector)).endswith("|bc:owed")
    assert notion.requests["comments"] == 1


def test_the_owed_mark_lives_beside_the_row_mark_and_the_digest() -> None:
    from app.connectors.sources.notion.connector import (
        _edit_part,
        _is_unread,
        _owes_block_comments,
    )
    from app.connectors.sources.notion.row_properties import (
        ROW_FORMAT,
        row_mark_of,
        with_row_mark,
    )

    revision = with_row_mark(f"{_EDITED}|comments:0123456789abcdef|bc:owed", ROW_FORMAT)
    assert revision == f"{_EDITED}|view:{ROW_FORMAT}|comments:0123456789abcdef|bc:owed"
    assert row_mark_of(revision) == ROW_FORMAT
    assert _owes_block_comments(revision) and not _is_unread(revision)
    assert _edit_part(revision) == _EDITED
    assert _owes_block_comments(with_row_mark(revision, "page1"))


@pytest.mark.asyncio
async def test_the_runs_status_counts_the_pages_that_owe_them() -> None:
    connector = _workspace(_Notion(blocks=3))
    await _sync(connector)
    connector._report_incomplete_reasons()
    assert connector.last_sync_summary == {"blockCommentsPending": 1}
    assert "skipped" not in connector.last_sync_summary  # indexed, not a part left unread


@pytest.mark.asyncio
@pytest.mark.parametrize("page_comments", [[], ["on the page"]])
async def test_an_owed_page_whose_blocks_carry_none_only_loses_its_mark(page_comments: list) -> None:
    """Indexed as it was: saved again, it would be indexed again for nothing."""
    notion = _Notion(blocks=10, comments={_PAGE: page_comments})
    connector = _workspace(notion)
    first = await _sync(connector)
    stored = _known(first)
    records = _Records()
    processor = connector.data_entities_processor
    processor.get_record_by_external_id.return_value = stored
    processor.batch_update_nodes = records.batch_update_nodes
    notion.requests.clear()
    assert await connector._records_for_search_object(_page(), "page", recheck_comments=True) is None
    assert notion.requests["comments"] == 11
    complete = first.removesuffix("|bc:owed")
    assert records.revisions == {"r-1": complete} and stored.external_revision_id == complete


@pytest.mark.asyncio
async def test_an_owed_page_keeps_its_mark_when_clearing_it_fails() -> None:
    """Not read: the re-check reads it again, the run counts it owed, and a full sync keeps it linked."""
    connector = _workspace(_Notion(blocks=3))
    stored = _known(f"{_EDITED}|comments:none|bc:owed")
    processor = connector.data_entities_processor
    processor.get_record_by_external_id.return_value = stored
    processor.batch_update_nodes = _Records(fails=True).batch_update_nodes
    processor.full_sync_running.return_value = True
    assert await connector._records_for_search_object(_page(), "page", recheck_comments=True) == []
    assert stored.external_revision_id == f"{_EDITED}|comments:none|bc:owed"
    assert _PAGE in connector._block_comments_deferred
    kept = [i for call in processor.note_kept_records.call_args_list for i in call.args[1]]
    assert "r-1" in kept


@pytest.mark.asyncio
async def test_an_owed_page_a_refused_re_check_left_unknown_streams_the_comments_it_could_read() -> None:
    """The re-check read b1's comment and was refused b2's: the page still owes them, and its stream keeps b1's."""
    notion = _Notion(blocks=4, comments={"b1": ["readable note"]})
    notion.comment_status["b2"] = 403
    connector = _workspace(notion)
    connector.data_entities_processor.batch_update_nodes = _Records().batch_update_nodes
    connector.data_entities_processor.get_record_by_external_id.return_value = _known(
        f"{_EDITED}|comments:none|bc:owed")
    rows = await connector._records_for_search_object(_page(), "page", recheck_comments=True)
    revision = rows[0][0].external_revision_id
    assert _owes_block_comments(revision)
    connector._sync_comments.clear()
    notion.requests.clear()
    assert "readable note" in await _stream(connector, revision)
    assert notion.requests["comments"] == 5


def _file(record_id: str, external_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=record_id, external_record_id=external_id, record_type=RecordType.FILE)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "deleted"), [
    # Owed, its own comments read: its read skips the blocks' comments, so a comment attachment a re-check saved is
    # not gone.
    ("2025-12-01T00:00:00.000Z|comments:none|bc:owed", ["f-body"]),
    # Owed, its comments unknown: read in full, which found no comment, so both are gone.
    ("2025-12-01T00:00:00.000Z|bc:owed", ["f-comment", "f-body"]),
    # Read in full before: both are gone from the page.
    ("2025-12-01T00:00:00.000Z", ["f-comment", "f-body"]),
])
async def test_an_edited_owed_page_keeps_the_comment_attachments_it_did_not_read(stored: str, deleted: list) -> None:
    connector = _workspace(_Notion(blocks=3))
    processor = connector.data_entities_processor
    processor.get_record_by_external_id.return_value = _known(stored)
    processor.get_records_by_parent.return_value = [_file("f-comment", "ca_c-b1-0_plan.pdf"), _file("f-body", "b9")]
    processor.on_record_deleted = AsyncMock()
    processor.full_sync_running.return_value = True
    await _sync(connector)
    assert [call.args[0] for call in processor.on_record_deleted.await_args_list] == deleted
    kept = [i for call in processor.note_kept_records.call_args_list for i in call.args[1]]
    assert ("f-comment" in kept) == ("f-comment" not in deleted)


@pytest.mark.asyncio
async def test_a_block_comment_the_re_check_cannot_read_keeps_the_page_owed() -> None:
    notion = _Notion(blocks=3)
    answer = notion.answer

    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/comments") and request.url.params.get("block_id") == "b1":
            return httpx.Response(500, json={"object": "error", "status": 500, "code": "internal_server_error"})
        return answer(request)

    notion.answer = failing
    connector = _workspace(notion)
    connector.data_entities_processor.get_record_by_external_id.return_value = _known(f"{_EDITED}|comments:none|bc:owed")
    assert await connector._records_for_search_object(_page(), "page", recheck_comments=True) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [f"{_EDITED}|comments:none|bc:owed", f"{_EDITED}|bc:owed"])
async def test_a_re_check_with_a_refused_read_keeps_the_owed_mark(stored: str) -> None:
    """The re-check did not read every block's comments: the page still owes them, and is not counted read. Over a
    page that indexed no comments, the new comment state alone is written, the mark kept."""
    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    notion.comment_status["b1"] = 403
    records = _Records()
    connector.data_entities_processor.batch_update_nodes = records.batch_update_nodes
    page = SimpleNamespace(**{**vars(_stored(stored)), "parent_external_record_id": None})
    connector.data_entities_processor.get_record_by_external_id.return_value = page
    rows = await connector._records_for_search_object(_page(), "page", recheck_comments=True)
    assert records.revisions == {"r-1": f"{_EDITED}|comments:refused|bc:owed"}  # never without the mark
    assert rows is None or all(_owes_block_comments(r.external_revision_id) for r, _ in rows
                               if r.external_record_id == _PAGE)
    assert _PAGE in connector._comments_refused


@pytest.mark.asyncio
async def test_a_reindex_marks_the_comments_unknown_through_the_real_data_store() -> None:
    """The stand-in above supplies the write itself: this one goes through ``GraphDataStore`` to the provider."""
    from unittest.mock import MagicMock

    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore

    class _Provider:
        def __init__(self, revisions: dict[str, str | None]) -> None:
            self.revisions = revisions

        async def compare_and_set_nodes(self, collection: str, field: str, rows: list) -> list[str]:
            assert (collection, field) == ("records", "externalRevisionId")
            written = [key for key, _, expected in rows if self.revisions.get(key) == expected]
            self.revisions.update({key: updates[field] for key, updates, _ in rows if key in written})
            return written

    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    revision = await _sync_edited(connector)
    stored = SimpleNamespace(**{**vars(_stored(revision)), "parent_external_record_id": None})
    provider = _Provider({"r-1": revision})
    _reindexing(connector, stored, _Store({}))
    connector.data_store_provider = GraphDataStore(MagicMock(), provider)  # type: ignore[arg-type]
    await connector.reindex_records([stored])
    assert provider.revisions == {"r-1": _EDITED}


# ---- a refused read is stored as refused, and the run says so ----------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "revision", "summary"), [
    (403, f"{_EDITED}|comments:refused", {"commentsUnread": 1}),
    (404, _EDITED, None),
])
async def test_a_refused_read_stores_its_cause_and_the_run_counts_it(status: int, revision: str, summary: object) -> None:
    notion = _Notion(blocks=4, comments={"b1": ["behind the refusal"]})
    connector = _workspace(notion)
    notion.comment_status["b1"] = status
    assert await _sync_edited(connector) == revision
    connector.last_sync_summary = None
    connector._report_incomplete_reasons()
    assert connector.last_sync_summary == summary
    notion.comment_status.clear()
    notion.requests.clear()
    assert "behind the refusal" in await _stream(connector, revision)  # never read as "none"


@pytest.mark.asyncio
async def test_a_page_read_in_full_again_leaves_the_refused_count() -> None:
    notion = _Notion(blocks=4)
    connector = _workspace(notion)
    notion.comment_status["b1"] = 403
    await _sync_edited(connector)
    notion.comment_status.clear()
    assert await _sync_edited(connector) == f"{_EDITED}|comments:none"
    connector.last_sync_summary = None
    connector._report_incomplete_reasons()
    assert connector.last_sync_summary is None


# ---- a change of the comment state alone is not a change of what was indexed -------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "refused", "written"), [
    # Stored by a refused read before the refusal had a part of its own: the same text, refused again.
    (_EDITED, {"b1": 403}, f"{_EDITED}|comments:refused"),
    (f"{_EDITED}|bc:owed", {"b1": 403}, f"{_EDITED}|comments:refused|bc:owed"),
    # Complete before, refused now, the same (no) comments found.
    (f"{_EDITED}|comments:none", {"b1": 403}, f"{_EDITED}|comments:refused"),
])
async def test_the_re_check_writes_a_new_comment_state_alone_without_indexing_the_page_again(
    stored: str, refused: dict[str, int], written: str,
) -> None:
    notion = _Notion(blocks=4)
    notion.comment_status.update(refused)
    connector = _workspace(notion)
    records = _Records()
    processor = connector.data_entities_processor
    processor.batch_update_nodes = records.batch_update_nodes
    processor.get_record_by_external_id.return_value = _known(stored)
    assert await connector._records_for_search_object(_page(), "page", recheck_comments=True) is None
    assert records.revisions == {"r-1": written}


def _stored_digest(revision: str) -> str:
    """``revision`` with the digest of the one comment ``c-b1-0`` in place of the placeholder."""
    from app.connectors.sources.notion.connector import _comment_digest

    digest = _comment_digest({"b1": [(_comment("c-b1-0", "b1", "kept"), "b1")]})
    return revision.replace("0123456789abcdef", digest or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "comments", "refused"), [
    # Edited in Notion since the refused read.
    ("2025-12-01T00:00:00.000Z|comments:refused", {}, {"b1": 403}),
    # Read comments granted since, and the page has some: the index lacks them.
    (f"{_EDITED}|comments:refused", {"b1": ["now readable"]}, {}),
    # Comments read in full before, refused now: the stored digest is indexed text.
    (f"{_EDITED}|comments:0123456789abcdef", {}, {"b1": 403}),
    # An incomplete read completed. What was indexed is what its stream read live, which the stored digest may not
    # cover: the comments found then and now can match while the index holds one deleted since.
    (f"{_EDITED}|comments:refused", {}, {}),
    (f"{_EDITED}|comments:refused", {}, {"b1": 404}),
    (f"{_EDITED}|comments:refused:0123456789abcdef", {"b1": ["kept"]}, {}),
    (f"{_EDITED}|comments:partial:0123456789abcdef", {"b1": ["kept"]}, {}),
])
async def test_the_re_check_saves_a_page_whose_indexed_text_changed(
    stored: str, comments: dict[str, list[str]], refused: dict[str, int],
) -> None:
    notion = _Notion(blocks=4, comments=comments)
    notion.comment_status.update(refused)
    connector = _workspace(notion)
    stored = _stored_digest(stored)
    records = _Records()
    processor = connector.data_entities_processor
    processor.batch_update_nodes = records.batch_update_nodes
    processor.get_record_by_external_id.return_value = _known(stored)
    rows = await connector._records_for_search_object(_page(), "page", recheck_comments=True)
    assert rows and rows[0][0].external_revision_id != stored
    assert records.revisions == {}


# ---- a refused read indexes the comments it could read ----------------------------------------------------------

async def _recheck(connector: NotionConnector, stored: str) -> tuple[object, _Records]:
    records = _Records()
    processor = connector.data_entities_processor
    processor.batch_update_nodes = records.batch_update_nodes
    processor.get_record_by_external_id.return_value = _known(stored)
    return await connector._records_for_search_object(_page(), "page", recheck_comments=True), records


@pytest.mark.asyncio
async def test_an_owed_page_a_refused_re_check_found_comments_on_is_saved() -> None:
    """Stored owing its block comments, none indexed; the re-check read b1's comment and was refused b2's."""
    notion = _Notion(blocks=4, comments={"b1": ["readable note"]})
    notion.comment_status["b2"] = 403
    connector = _workspace(notion)
    rows, records = await _recheck(connector, f"{_EDITED}|bc:owed")
    assert records.revisions == {}
    assert rows and rows[0][0].external_revision_id.startswith(f"{_EDITED}|comments:refused:")
    assert _owes_block_comments(rows[0][0].external_revision_id)
    connector._sync_comments.clear()
    assert "readable note" in await _stream(connector, rows[0][0].external_revision_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "later"), [
    ({"b2": 403}, {}),  # the refusal gone
    ({"b2": 403}, {"b2": 404}),  # the refused block gone
    ({"b2": 404}, {}),  # a block gone during the first read
])
async def test_a_comment_a_refused_read_indexed_leaves_the_index_once_it_is_gone(
    first: dict[str, int], later: dict[str, int],
) -> None:
    notion = _Notion(blocks=4, comments={"b1": ["resolved since"]})
    notion.comment_status.update(first)
    connector = _workspace(notion)
    stored = await _sync_edited(connector)
    assert "comments:refused:" in stored or "comments:partial:" in stored
    notion.comments.clear()
    notion.comment_status.clear()
    notion.comment_status.update(later)
    rows, records = await _recheck(connector, stored)
    assert records.revisions == {}  # saved, so indexed again
    revision = rows[0][0].external_revision_id
    assert revision in (f"{_EDITED}|comments:none", _EDITED, f"{_EDITED}|comments:refused")
    connector._sync_comments.clear()
    assert "resolved since" not in await _stream(connector, revision)


@pytest.mark.asyncio
async def test_a_comment_only_the_stream_of_a_refused_read_indexed_leaves_the_index_once_it_is_gone() -> None:
    """The sync read b1's comment and was refused b2's; b2 became readable before the page streamed, so the index holds
    both. b2's comment is deleted, and the re-check finds b1's alone: the comments its sync found."""
    notion = _Notion(blocks=4, comments={"b1": ["kept"], "b2": ["deleted since"]})
    notion.comment_status["b2"] = 403
    connector = _workspace(notion)
    stored = await _sync_edited(connector)
    assert stored.startswith(f"{_EDITED}|comments:refused:")
    notion.comment_status.clear()
    connector._sync_comments.clear()
    assert "deleted since" in await _stream(connector, stored)
    del notion.comments["b2"]
    rows, records = await _recheck(connector, stored)
    assert records.revisions == {}  # saved, so indexed again
    revision = rows[0][0].external_revision_id
    assert revision.startswith(f"{_EDITED}|comments:") and "refused" not in revision
    assert "deleted since" not in await _stream(connector, revision)
