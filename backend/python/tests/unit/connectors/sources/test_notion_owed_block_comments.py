"""The owed pass: the comments on the blocks of pages a first read saved without them, read by the comment re-check
after the walk, the most recently edited first, within a request budget. The owed mark on each page is the checkpoint."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.notion.connector import NotionConnector
from app.connectors.sources.notion.per_user import acting_as
from app.models.entities import RecordType
from tests.unit.connectors.sources.test_notion_per_user_access import _connection
from tests.unit.connectors.sources.test_notion_sync_cost import _bare, _SyncPoint

_MINUTE = 60 * 1000


def _stored(page_id: str, edited: str, owed: bool = True) -> SimpleNamespace:
    revision = f"{edited}|comments:none" + ("|bc:owed" if owed else "")
    return SimpleNamespace(id=f"r-{page_id}", external_record_id=page_id, external_revision_id=revision)


def _reads(connector: NotionConnector, cost: int = 11, fail: frozenset = frozenset()) -> list[str]:
    """Fake page reads that each spend ``cost`` requests; a page in ``fail`` cannot be read."""
    reads: list[str] = []

    async def read(obj: dict, _type: str, *, recheck_comments: bool = False) -> list | None:
        assert recheck_comments
        reads.append(obj["id"])
        connector._requests += cost
        return [] if obj["id"] in fail else None

    connector._records_for_search_object = read
    return reads


def _world(*pages: tuple[str, str, bool]) -> tuple[dict[str, dict[str, Any]], dict[str, SimpleNamespace]]:
    stored = {p: _stored(p, edited, owed) for p, edited, owed in pages}
    return {p: {"id": p} for p in stored}, stored


@pytest.mark.asyncio
async def test_owed_pages_are_read_the_most_recently_edited_first() -> None:
    connector = _bare()
    reads = _reads(connector)
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True), ("b", "2026-03-01T00:00:00.000Z", True),
                          ("c", "2026-02-01T00:00:00.000Z", True), ("d", "2026-04-01T00:00:00.000Z", False))
    await connector._read_owed_block_comments(live, stored)
    assert reads == ["b", "c", "a"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("since_ms", "pages"), [(None, 491), (10 * _MINUTE, 82), (0, 0)])
async def test_the_pass_spends_at_most_half_of_what_the_time_since_the_last_run_allows(
        since_ms: int | None, pages: int) -> None:
    """3 requests a second, half of it: an hour assumed with no record of the last run is 5,400 requests, and pages
    of 11 requests each fit 491 times (the last one starts within the budget)."""
    from unittest.mock import patch

    now = 10**12
    connector = _bare({} if since_ms is None else {"after": "", "at": now - since_ms})
    reads = _reads(connector, cost=11)
    live, stored = _world(*((f"p{i:04d}", f"2026-01-01T00:{i % 60:02d}:00.000Z", True) for i in range(1000)))
    with patch("app.connectors.sources.notion.connector.get_epoch_timestamp_in_ms", return_value=now):
        await connector._read_owed_block_comments(live, stored)
    assert len(reads) == pages


@pytest.mark.asyncio
async def test_the_budget_is_shared_by_every_persons_pass_in_a_run() -> None:
    connector = _bare({"after": "", "at": 10**12})
    reads = _reads(connector, cost=100)
    connector._owed_budget = 250
    live, stored = _world(*((f"p{i}", "2026-01-01T00:00:00.000Z", True) for i in range(10)))
    await connector._read_owed_block_comments(live, stored)
    await connector._read_owed_block_comments(live, stored)
    assert len(reads) == 3


@pytest.mark.asyncio
async def test_a_page_the_pass_could_not_read_stays_owed_and_the_run_stays_complete() -> None:
    connector = _bare()
    connector.data_entities_processor.get_records_by_record_type = AsyncMock(return_value=[])
    _reads(connector, fail=frozenset({"a"}))
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True))
    await connector._read_owed_block_comments(live, stored)
    coverage = connector.full_sync_coverage()
    assert coverage.complete is True and coverage.read_failed is True
    connector._report_incomplete_reasons()
    assert connector.last_sync_summary["blockCommentsPending"] == 1


@pytest.mark.asyncio
async def test_the_rotation_leaves_owed_pages_to_the_owed_pass() -> None:
    _, stored = _world(("a", "2026-01-01T00:00:00.000Z", True), ("b", "2026-01-01T00:00:00.000Z", False))
    assert NotionConnector._read_page_ids(stored) == {"b"}


@pytest.mark.asyncio
async def test_a_person_whose_token_reads_no_comments_clears_no_mark() -> None:
    connector = _bare(comments_status=403)
    reads = _reads(connector)
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True))
    with acting_as(_connection("u1")):
        await connector._read_owed_block_comments(live, stored)
    assert reads == []


@pytest.mark.asyncio
async def test_a_page_read_in_full_leaves_the_pending_count() -> None:
    connector = _bare()
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True), ("b", "2026-01-02T00:00:00.000Z", True))

    async def read(obj: dict, _type: str, *, recheck_comments: bool = False) -> None:
        connector._block_comments_deferred.discard(obj["id"])  # what a full read does
        if obj["id"] == "b":
            connector._owed_budget = 0

    connector._records_for_search_object = read
    await connector._read_owed_block_comments(live, stored)
    connector._report_incomplete_reasons()
    assert connector.last_sync_summary == {"blockCommentsPending": 1}


@pytest.mark.asyncio
async def test_a_page_whose_comments_were_refused_is_not_counted_read() -> None:
    connector = _bare()
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True))

    async def read(obj: dict, _type: str, *, recheck_comments: bool = False) -> None:
        connector._comments_refused.add(obj["id"])  # what a read with a refused comments request does

    connector._records_for_search_object = read
    await connector._read_owed_block_comments(live, stored)
    assert "a" not in connector._comments_saved


@pytest.mark.asyncio
async def test_a_page_whose_cleared_mark_could_not_be_written_is_not_counted_read() -> None:
    """Through the real page read: its blocks carry none, but the revision write failed, so it still owes them."""
    from tests.unit.connectors.sources.test_notion_comment_cost import (
        _EDITED,
        _PAGE,
        _known,
        _Notion,
        _page,
        _Records,
        _workspace,
    )

    connector = _workspace(_Notion(blocks=3))
    stored = _known(f"{_EDITED}|comments:none|bc:owed")
    connector.data_entities_processor.get_record_by_external_id.return_value = stored
    connector.data_entities_processor.batch_update_nodes = _Records(fails=True).batch_update_nodes
    connector.pages_sync_point = _SyncPoint()
    connector._owed_budget = 1000
    await connector._read_owed_block_comments({_PAGE: _page()}, {_PAGE: stored})
    assert _PAGE not in connector._comments_saved
    assert connector.full_sync_coverage().read_failed is True
    connector._report_incomplete_reasons()
    assert connector.last_sync_summary["blockCommentsPending"] == 1


@pytest.mark.asyncio
async def test_a_person_with_nothing_owed_leaves_the_next_person_the_runs_budget() -> None:
    """Each person's pass runs the owed pass and then the re-check, which writes when it ran. The budget is planned
    from the last run's time at the first pass, even one with nothing owed, not from the time this run wrote."""
    from unittest.mock import patch

    now = 10**12
    connector = _bare({"after": "", "at": now - 60 * _MINUTE})
    reads = _reads(connector)
    with patch("app.connectors.sources.notion.connector.get_epoch_timestamp_in_ms", return_value=now):
        live, stored = _world(("done", "2026-01-01T00:00:00.000Z", False))
        await connector._read_owed_block_comments(live, stored)
        await connector._recheck_page_comments(live, connector._read_page_ids(stored))
        assert connector.pages_sync_point.point["at"] == now
        live, stored = _world(("owed", "2026-01-01T00:00:00.000Z", True))
        await connector._read_owed_block_comments(live, stored)
    assert reads == ["done", "owed"]


def _file(record_id: str, page_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=record_id, record_type=RecordType.FILE, parent_external_record_id=page_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("full_sync", [True, False])
async def test_a_listed_owed_page_the_pass_could_not_read_stays_linked_through_a_full_sync(full_sync: bool) -> None:
    """Nothing wrote it, and a read failure leaves the run complete: unnoted, the unlink after a full sync strips it."""
    connector = _bare()
    processor = connector.data_entities_processor
    processor.full_sync_running = MagicMock(return_value=full_sync)
    processor.note_kept_records = MagicMock()
    processor.get_records_by_record_type = AsyncMock(return_value=[_file("f-1", "a"), _file("f-other", "elsewhere")])
    _reads(connector, fail=frozenset({"a"}))
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True))
    await connector._read_owed_block_comments(live, stored)
    kept = [i for call in processor.note_kept_records.call_args_list for i in call.args[1]]
    assert kept == (["r-a", "f-1"] if full_sync else [])
    assert connector.full_sync_coverage().complete is True


@pytest.mark.asyncio
async def test_an_owed_page_that_could_not_be_kept_leaves_the_run_incomplete() -> None:
    connector = _bare()
    processor = connector.data_entities_processor
    processor.full_sync_running = MagicMock(return_value=True)
    processor.get_records_by_record_type = AsyncMock(side_effect=RuntimeError("graph down"))
    _reads(connector, fail=frozenset({"a"}))
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True))
    await connector._read_owed_block_comments(live, stored)
    assert connector.full_sync_coverage().complete is False


@pytest.mark.asyncio
async def test_the_listed_owed_pages_past_the_budget_stay_linked_through_a_full_sync() -> None:
    """Nothing wrote them either. Their files come from one read, however many pages the budget leaves."""
    connector = _bare()
    processor = connector.data_entities_processor
    processor.full_sync_running = MagicMock(return_value=True)
    processor.note_kept_records = MagicMock()
    processor.get_records_by_record_type = AsyncMock(return_value=[_file("f-a", "a"), _file("f-b", "b")])
    reads = _reads(connector, cost=100)
    connector._owed_budget = 100
    live, stored = _world(("a", "2026-01-01T00:00:00.000Z", True), ("b", "2026-01-02T00:00:00.000Z", True),
                          ("c", "2026-01-03T00:00:00.000Z", True))
    await connector._read_owed_block_comments(live, stored)
    assert reads == ["c"]
    kept = [i for call in processor.note_kept_records.call_args_list for i in call.args[1]]
    assert sorted(kept) == ["f-a", "f-b", "r-a", "r-b"]
    assert processor.get_records_by_record_type.await_count == 1
    assert connector.full_sync_coverage().complete is True


@pytest.mark.asyncio
async def test_a_page_this_run_read_in_full_is_not_counted_owed_from_the_listings_snapshot() -> None:
    """The reconcile's snapshot still shows the mark a read this run cleared."""
    from tests.unit.connectors.sources.test_notion_comment_cost import (
        _PAGE,
        _known,
        _Notion,
        _page,
        _workspace,
    )

    connector = _workspace(_Notion(blocks=3))
    snapshot = _known("2025-12-01T00:00:00.000Z|bc:owed")  # comments unknown: an edit reads them all
    connector.data_entities_processor.get_record_by_external_id.return_value = snapshot
    rows = await connector._records_for_search_object(_page(), "page")
    assert "bc:owed" not in rows[0][0].external_revision_id
    connector.pages_sync_point = _SyncPoint()
    connector._owed_budget = 0
    await connector._read_owed_block_comments({_PAGE: _page()}, {_PAGE: snapshot})
    connector._report_incomplete_reasons()
    assert "blockCommentsPending" not in (connector.last_sync_summary or {})


@pytest.mark.asyncio
async def test_a_page_whose_owed_read_was_refused_waits_behind_the_pages_never_tried() -> None:
    """A refused read stores its comments as unknown. Newest first alone, a page refused every run spends every run's
    budget, and older owed pages never get a turn."""
    connector = _bare()
    reads = _reads(connector, cost=100)
    connector._owed_budget = 100
    stored = {
        "refused": SimpleNamespace(id="r-refused", external_record_id="refused",
                                   external_revision_id="2026-03-01T00:00:00.000Z|bc:owed"),
        "older": _stored("older", "2026-01-01T00:00:00.000Z"),
    }
    await connector._read_owed_block_comments({i: {"id": i} for i in stored}, stored)
    assert reads == ["older"]


@pytest.mark.asyncio
async def test_a_page_whose_owed_read_failed_waits_behind_the_others_next_run() -> None:
    """A failed read leaves the revision as it was. Kept in the re-check's point, the page goes last next run: read
    first every run, a page that always fails would spend every run's budget."""
    connector = _bare()
    reads = _reads(connector, cost=100, fail=frozenset({"newest"}))
    live, stored = _world(("newest", "2026-03-01T00:00:00.000Z", True), ("older", "2026-01-01T00:00:00.000Z", True))
    for _ in range(2):
        connector._forget_last_run()
        connector._owed_budget = 100
        await connector._read_owed_block_comments(live, stored)
    assert reads == ["newest", "older"]
    assert connector.pages_sync_point.point["owed_failed"] == ["newest"]
    connector._forget_last_run()
    connector._owed_budget = 100
    reads = _reads(connector, cost=100)  # it reads now
    await connector._read_owed_block_comments(live, {"newest": stored["newest"]})
    assert reads == ["newest"]
    assert connector.pages_sync_point.point["owed_failed"] == []


@pytest.mark.asyncio
async def test_a_page_one_persons_pass_failed_and_the_next_read_leaves_the_failed_list() -> None:
    """In per-user mode each person's pass writes the list. One pass failed the page, the next read it: the list is
    back to what the run first read, but not to what was stored since."""
    connector = _bare()
    live, stored = _world(("newest", "2026-03-01T00:00:00.000Z", True))
    connector._owed_budget = 1000
    _reads(connector, fail=frozenset({"newest"}))
    with acting_as(_connection("u1")):
        await connector._read_owed_block_comments(live, stored)
    assert connector.pages_sync_point.point["owed_failed"] == ["newest"]
    _reads(connector)
    with acting_as(_connection("u2")):
        await connector._read_owed_block_comments(live, stored)
    assert connector.pages_sync_point.point["owed_failed"] == []


@pytest.mark.asyncio
async def test_the_pages_whose_owed_reads_failed_take_turns_oldest_failure_first() -> None:
    """A fails every run; B failed once, before. Newest first among them, A, the newer, would spend every run's
    budget and B would never be read again. A page that fails goes to the end of the queue."""
    connector = _bare({"after": "", "at": 10**12, "owed_failed": ["a", "b"]})
    reads = _reads(connector, cost=100, fail=frozenset({"a"}))
    live, stored = _world(("a", "2026-03-01T00:00:00.000Z", True), ("b", "2026-01-01T00:00:00.000Z", True))
    for _ in range(3):
        connector._forget_last_run()
        connector._owed_budget = 100
        await connector._read_owed_block_comments(live, stored)
        if "b" in connector._comments_saved:
            del stored["b"]  # read: it no longer owes them
    assert reads == ["a", "b", "a"]
    assert connector.pages_sync_point.point["owed_failed"] == ["a"]


@pytest.mark.asyncio
async def test_the_pages_notion_refuses_every_run_take_turns_too() -> None:
    """Refused, a page stays owed like a failed one. Newest first among them, the newer one would spend every run's
    budget and the older one would never be read."""
    connector = _bare()
    reads: list[str] = []

    async def refused(obj: dict, _type: str, *, recheck_comments: bool = False) -> None:
        reads.append(obj["id"])
        connector._requests += 100
        connector._comments_refused.add(obj["id"])

    connector._records_for_search_object = refused
    stored = {i: SimpleNamespace(id=f"r-{i}", external_record_id=i, external_revision_id=f"{edited}|bc:owed")
              for i, edited in (("newer", "2026-03-01T00:00:00.000Z"), ("older", "2026-01-01T00:00:00.000Z"))}
    for _ in range(3):
        connector._forget_last_run()
        connector._owed_budget = 100
        await connector._read_owed_block_comments({i: {"id": i} for i in stored}, stored)
    assert reads == ["newer", "older", "newer"]
    assert connector.pages_sync_point.point["owed_failed"] == ["older", "newer"]
