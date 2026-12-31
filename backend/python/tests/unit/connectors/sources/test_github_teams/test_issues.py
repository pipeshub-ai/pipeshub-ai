"""Unit tests for github_teams IssuesSync.

Covers:
- fetch_issues_batched: drops PR stubs when ``html_url`` contains ``/pull/``
  (``PullRequestsSync`` pages ``/pulls`` on its own).
- _process_issue_to_ticket: field mapping (labels, assignees, external ids).
- parse_repo_id_and_number_from_record: external id parsing round-trip.
- check_and_fetch_updated_ticket_for_reindex: unchanged revision -> None;
  changed revision -> returns a fresh (record, permissions) pair.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.record_links import mentions_in
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.core.registry.filters import Filter, FilterCollection, SyncFilterKey
from app.connectors.sources.github_teams.common.utils import epoch_ms_or_now
from app.connectors.sources.github_teams.constants import REINDEX_SKIP
from app.connectors.sources.github_teams.issues import IssuesSync
from app.models.entities import TicketRecord
from app.models.work_state import StateCategory
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_mock_connector,
    make_repo,
    ok_response,
)

pytestmark = pytest.mark.anyio


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


class _ListedIssue(SimpleNamespace):
    """An issue as it comes out of a ``PaginatedList``.

    Real list-derived objects are built with ``completed=False``, so reading
    ``.raw_data`` calls ``_completeIfNeeded()`` and fires ``GET /issues/{n}`` —
    one blocking request per issue. Raising turns that N+1 into a test failure
    rather than a sync that is merely slow.
    """

    @property
    def raw_data(self) -> dict:
        raise AssertionError(
            "raw_data completes a list-derived issue (one GET each); "
            "use listing_payload() to read the stored listing payload"
        )


def _issue(
    *, number: int = 1, is_pr: bool = False, title: str = "Bug", state: str = "open",
    state_reason: str | None = None, issue_type: str | None = None,
    parent_issue_url: str | None = None,
    field_priority: str | None = None,
    blocked_by: int | None = None,
    blocking: int | None = None,
    milestone: dict | None = None,
) -> SimpleNamespace:
    # type, parent_issue_url and issue_field_values ride the listing payload but
    # are not parsed by PyGithub 2.8, so they are read off _rawData directly.
    raw_data: dict = {}
    if milestone is not None:
        raw_data["milestone"] = milestone
    if issue_type:
        raw_data["type"] = {"name": issue_type}
    if parent_issue_url:
        raw_data["parent_issue_url"] = parent_issue_url
    if field_priority:
        raw_data["issue_field_values"] = [{
            "issue_field_id": 45257346,
            "data_type": "single_select",
            "issue_field_name": "Priority",
            "value": 79211123,
            "single_select_option": {"id": 79211123, "name": field_priority, "color": "red"},
        }]
    if blocked_by is not None or blocking is not None:
        raw_data["issue_dependencies_summary"] = {
            "blocked_by": blocked_by or 0, "total_blocked_by": blocked_by or 0,
            "blocking": blocking or 0, "total_blocking": blocking or 0,
        }
    return _ListedIssue(
        number=number,
        title=title,
        state=state,
        state_reason=state_reason,
        _rawData=raw_data,
        user=SimpleNamespace(login="reporter-bob", id=901),
        body="issue body",
        labels=[SimpleNamespace(name="bug")],
        assignees=[SimpleNamespace(login="alice", id=801)],
        # GitHub gives PR items a /pull/ html_url; that, not `.pull_request`,
        # is what distinguishes them without triggering a lazy fetch.
        html_url=(
            f"https://github.com/acme/widgets/pull/{number}" if is_pr
            else f"https://github.com/acme/widgets/issues/{number}"
        ),
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2024, 1, 2, tzinfo=timezone.utc),
        closed_at=datetime(2024, 1, 2, tzinfo=timezone.utc) if state == "closed" else None,
        pull_request=SimpleNamespace() if is_pr else None,
    )


def _assert_finished_and_place_cleared(sync: IssuesSync) -> None:
    """The listing kept its place per page and, once it finished, moved the watermark and dropped the place."""
    (_group, written), _ = sync._write_checkpoint.await_args
    assert "last_sync_time" in written
    assert written["listing_resume_page"] is None


class TestFetchIssuesBatched:
    async def test_pr_stubs_are_skipped_entirely(self) -> None:
        """The /issues listing returns PR stubs too, but they lack head refs and
        reviewers — recovering those cost one get_pull per PR, the single
        largest expense in a sync. PRs now page from /pulls instead, so these
        stubs must be dropped here rather than mapped."""
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issues": ok_response([_issue(number=1, is_pr=False), _issue(number=2, is_pr=True)]),
            "list_issue_comments": ok_response([]),
        })
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None

        sync = IssuesSync(c)
        await sync.fetch_issues_batched(repo)

        persisted = c.data_entities_processor.on_new_records.call_args.args[0]
        assert len(persisted) == 1
        assert persisted[0][0].record_name == "Bug"
        assert persisted[0][0].record_type.value == "TICKET"

    async def test_checkpoint_not_advanced_when_a_batch_fails(self) -> None:
        """The checkpoint is committed only after the whole sweep: committing
        on a later batch's success would move past an earlier failure, and
        those issues would never be re-fetched."""
        c = make_mock_connector()
        c.batch_size = 1
        repo = make_repo(repo_id=1)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issues": ok_response([_issue(number=1), _issue(number=2)]),
        })
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        # First batch fails, second succeeds.
        c.data_entities_processor.on_new_records = AsyncMock(side_effect=[Exception("boom"), None])

        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()

        await sync.fetch_issues_batched(repo)

        sync._write_checkpoint.assert_not_awaited()

    async def test_checkpoint_advances_once_when_all_batches_succeed(self) -> None:
        c = make_mock_connector()
        c.batch_size = 1
        repo = make_repo(repo_id=1)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issues": ok_response([_issue(number=1), _issue(number=2)]),
        })
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None

        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()

        await sync.fetch_issues_batched(repo)

        # One commit per record group, at the end — not one per batch.
        sync._write_checkpoint.assert_awaited_once()

    async def test_pages_and_persists_each_page_as_one_batch(self) -> None:
        """The page IS the batch: one build, one persist call, one transaction.
        Re-chunking by a constant only split each page into a full batch plus
        an under-filled one, doubling the write transactions."""
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        full_page = [_issue(number=n) for n in range(100)]
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issues": ok_response(full_page),
            "list_issue_comments": ok_response([]),
        })
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None

        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()
        # Second page short -> listing exhausted.
        pages = [ok_response(full_page), ok_response([_issue(number=999)])]
        c.runtime.ds_call.side_effect = lambda m, *a, **k: pages.pop(0) if not pages == [] else None

        await sync.fetch_issues_batched(repo)

        # 100 issues in one page -> a single on_new_records call, not two.
        first_call = c.data_entities_processor.on_new_records.call_args_list[0]
        assert len(first_call.args[0]) == 100

    async def test_follows_the_listing_cursor_past_the_first_page(self) -> None:
        """GitHub refuses page numbers past 10,000 items on the issues listing, and
        pull requests count towards them. The sync must read on with the cursor
        GitHub hands out, not with a page number GitHub would refuse."""
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        first = ok_response([_issue(number=n) for n in range(100)])
        first.next_cursor = "cursor-2"
        second = ok_response([_issue(number=500)])
        calls: list[dict] = []

        def ds_call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.list_issues:
                calls.append(kwargs)
                return [first, second][len(calls) - 1]
            return ok_response([])

        c.runtime.ds_call.side_effect = ds_call
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()

        await sync.fetch_issues_batched(repo)

        assert [k.get("after") for k in calls] == [None, "cursor-2"]
        _assert_finished_and_place_cleared(sync)

    async def test_a_full_cursor_page_without_a_next_link_ends_the_listing(self) -> None:
        """GitHub sends no next link on the cursor page that holds the rest of the
        listing, even when that page is full. Asking for a page number then would
        be refused past the limit, and the checkpoint would never be written."""
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        first = ok_response([_issue(number=n) for n in range(100)])
        first.next_cursor = "cursor-2"
        last = ok_response([_issue(number=n) for n in range(100, 200)])  # full, no next link
        calls: list[dict] = []

        def ds_call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.list_issues:
                calls.append(kwargs)
                return [first, last][len(calls) - 1]
            return ok_response([])

        c.runtime.ds_call.side_effect = ds_call
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()

        assert await sync.fetch_issues_batched(repo) is True

        assert len(calls) == 2
        _assert_finished_and_place_cleared(sync)

    async def test_a_repeated_cursor_stops_without_advancing_the_checkpoint(self) -> None:
        """A cursor that does not move would page forever."""
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        page = ok_response([_issue(number=n) for n in range(100)])
        page.next_cursor = "stuck"
        calls: list[dict] = []

        def ds_call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.list_issues:
                calls.append(kwargs)
                assert len(calls) <= 3, "the listing kept paging on a cursor that never moved"
                return page
            return ok_response([])

        c.runtime.ds_call.side_effect = ds_call
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()

        assert await sync.fetch_issues_batched(repo) is False

        assert len(calls) == 2
        writes = [call.args[1] for call in sync._write_checkpoint.await_args_list]
        assert not any("last_sync_time" in w for w in writes), "the watermark moved"
        # The place kept after page 1 is dropped: it leads to the same stuck cursor.
        assert writes[-1]["listing_resume_page"] is None

    async def test_without_a_cursor_the_next_page_number_is_read(self) -> None:
        """A server that offers no cursor is still read to the end, by page number."""
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        pages = [ok_response([_issue(number=n) for n in range(100)]), ok_response([])]
        calls: list[dict] = []

        def ds_call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.list_issues:
                calls.append(kwargs)
                return pages[len(calls) - 1]
            return ok_response([])

        c.runtime.ds_call.side_effect = ds_call
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()

        await sync.fetch_issues_batched(repo)

        assert [(k.get("page"), k.get("after")) for k in calls] == [(1, None), (2, None)]

    async def test_page_failure_does_not_advance_the_checkpoint(self) -> None:
        """Committing past a failed page would skip those issues permanently."""
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issues": failed_response("500", status_code=500),
        })

        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()

        await sync.fetch_issues_batched(repo)

        sync._write_checkpoint.assert_not_awaited()

    async def test_no_issues_is_noop(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.runtime.ds_call.return_value = ok_response([])

        sync = IssuesSync(c)
        await sync.fetch_issues_batched(repo)

        c.data_entities_processor.on_new_records.assert_not_awaited()

    async def test_fetch_failure_logs_and_returns(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=1)
        c.runtime.ds_call.return_value = failed_response("500 error")

        sync = IssuesSync(c)
        await sync.fetch_issues_batched(repo)

        c.data_entities_processor.on_new_records.assert_not_awaited()


_RESUME = {
    "listing_resume_page": 2,
    "listing_resume_cursor": "cursor-2",
    "listing_resume_since": None,
    "listing_resume_watermark": 1_800_000_000_000,
    "listing_resume_created": 100,
    "listing_resume_top": 99,
    "listing_resume_window": None,
}


def _rolling(operator: str) -> FilterCollection:
    return FilterCollection(filters=[Filter(
        key=SyncFilterKey.MODIFIED.value, type="datetime", operator=operator, value=None,
    )])


class TestResumeInterruptedListing:
    """A listing longer than one hour's rate limit used to start again from the
    first page every sync, and so never finished: Apache Arrow's reached page
    454 of about 490 and began again. It now reads on from where it stopped."""

    @staticmethod
    def _sync(c: object, checkpoint: dict) -> IssuesSync:
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value=dict(checkpoint))
        sync._write_checkpoint = AsyncMock()
        sync._reconcile_removed_issues = AsyncMock(return_value=(True, 5, None))
        return sync

    async def test_a_failure_past_the_first_page_saves_where_it_stopped(self) -> None:
        c = make_mock_connector()
        first = ok_response([_issue(number=n) for n in range(100)])
        first.next_cursor = "cursor-2"
        c.runtime.ds_call = AsyncMock(side_effect=[first, failed_response("rate limited", status_code=429)])
        sync = self._sync(c, {})

        assert await sync.fetch_issues_batched(make_repo(repo_id=1)) is False

        sync._write_checkpoint.assert_awaited_with("1-work-items", {
            "listing_resume_page": 2,
            "listing_resume_cursor": "cursor-2",
            "listing_resume_since": None,
            "listing_resume_watermark": epoch_ms_or_now(datetime(2024, 1, 2, tzinfo=timezone.utc)),
            "listing_resume_created": 100,
            "listing_resume_top": 99,
            "listing_resume_window": None,
        })

    async def test_a_sync_stopped_between_pages_keeps_its_place(self) -> None:
        """A sync stopped while it waits for a page (a restart during a rate-limit wait) reads on
        from the page it reached, not from page 1: the place is kept before the next page is asked."""
        c = make_mock_connector()
        first = ok_response([_issue(number=n) for n in range(100)])
        first.next_cursor = "cursor-2"
        c.runtime.ds_call = AsyncMock(side_effect=[first, asyncio.CancelledError()])
        sync = self._sync(c, {})

        with pytest.raises(asyncio.CancelledError):
            await sync.fetch_issues_batched(make_repo(repo_id=1))

        sync._write_checkpoint.assert_awaited_once_with("1-work-items", {
            "listing_resume_page": 2,
            "listing_resume_cursor": "cursor-2",
            "listing_resume_since": None,
            "listing_resume_watermark": epoch_ms_or_now(datetime(2024, 1, 2, tzinfo=timezone.utc)),
            "listing_resume_created": 100,
            "listing_resume_top": 99,
            "listing_resume_window": None,
        })

    async def test_a_completed_listing_clears_its_place_where_nulls_are_kept(self) -> None:
        """ArangoDB keeps a field written as null (UPDATE without keepNull: false), so the start
        checkpoint can already hold the cleared place. A run that kept a place per page and then
        finished with the watermark and total unchanged must still write the clear, or the next
        sync reads on from the last page this one reached."""
        c = make_mock_connector()
        first = ok_response([_issue(number=n) for n in range(100)])
        first.next_cursor = "cursor-2"
        c.runtime.ds_call = AsyncMock(side_effect=[first, ok_response([_issue(number=500)])])
        watermark = epoch_ms_or_now(datetime(2024, 1, 2, tzinfo=timezone.utc))
        sync = self._sync(c, {"last_sync_time": watermark, "issue_total": 5, **dict.fromkeys(_RESUME)})

        assert await sync.fetch_issues_batched(make_repo(repo_id=1)) is True

        (_group, written), _ = sync._write_checkpoint.await_args
        assert all(written[k] is None for k in _RESUME), written

    async def test_the_next_sync_reads_on_from_the_saved_place(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_issue(number=500)]))
        sync = self._sync(c, _RESUME)

        assert await sync.fetch_issues_batched(make_repo(repo_id=1)) is True

        kwargs = c.runtime.ds_call.await_args.kwargs
        assert (kwargs["page"], kwargs["after"]) == (2, "cursor-2")
        # Issues created on the pages read before count towards the total check.
        assert sync._reconcile_removed_issues.await_args.args[3] == 101
        (group, written), _ = sync._write_checkpoint.await_args
        # The watermark is the newest issue of the whole listing, read before the stop.
        assert written["last_sync_time"] == _RESUME["listing_resume_watermark"]
        assert all(written[k] is None for k in _RESUME)

    async def test_a_place_read_back_without_its_null_fields_reads_on(self) -> None:
        """Neo4j drops a property set to null, so a place saved with no window comes back
        without its start."""
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_issue(number=500)]))
        place = {k: v for k, v in _RESUME.items() if v is not None}
        sync = self._sync(c, place)

        assert await sync.fetch_issues_batched(make_repo(repo_id=1)) is True

        kwargs = c.runtime.ds_call.await_args.kwargs
        assert (kwargs["page"], kwargs["after"], kwargs["since"]) == (2, "cursor-2", None)

    async def test_a_saved_place_from_another_window_is_not_used(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_issue(number=500)]))
        sync = self._sync(c, {**_RESUME, "listing_resume_since": 1_600_000_000_000})

        await sync.fetch_issues_batched(make_repo(repo_id=1))

        kwargs = c.runtime.ds_call.await_args.kwargs
        assert (kwargs["page"], kwargs["after"]) == (1, None)

    async def test_a_saved_place_github_refuses_is_forgotten(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=failed_response("bad cursor", status_code=422))
        sync = self._sync(c, _RESUME)

        assert await sync.fetch_issues_batched(make_repo(repo_id=1)) is False

        sync._write_checkpoint.assert_awaited_once_with("1-work-items", dict.fromkeys(_RESUME))

    async def test_a_place_without_a_cursor_reads_the_page_before_again(self) -> None:
        """A page number is an offset. An issue removed from a page already read moves a
        later one onto it, so reading on starts a page early."""
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_issue(number=500)]))
        sync = self._sync(c, {**_RESUME, "listing_resume_page": 4, "listing_resume_cursor": None})

        await sync.fetch_issues_batched(make_repo(repo_id=1))

        kwargs = c.runtime.ds_call.await_args.kwargs
        assert (kwargs["page"], kwargs["after"]) == (3, None)

    async def test_a_failed_removal_check_keeps_the_place(self) -> None:
        """The watermark is not committed when the check fails, so the next sync must read
        on from the place again rather than start from page 1."""
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_issue(number=500)]))
        sync = self._sync(c, _RESUME)
        sync._reconcile_removed_issues = AsyncMock(return_value=(False, None, None))

        assert await sync.fetch_issues_batched(make_repo(repo_id=1)) is False

        sync._write_checkpoint.assert_not_awaited()

    async def test_turning_issues_off_forgets_the_place(self) -> None:
        c = make_mock_connector()
        c.issue_reconciler.remove_all = AsyncMock()
        repo = make_repo(repo_id=1)
        repo.has_issues = False
        sync = self._sync(c, {**_RESUME, "issue_total": 40})

        await sync.fetch_issues_batched(repo)

        sync._write_checkpoint.assert_awaited_once_with(
            "1-work-items", {"issue_total": 0, **dict.fromkeys(_RESUME)},
        )

    async def test_a_rate_limit_at_the_saved_place_keeps_it(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=failed_response("rate limited", status_code=429))
        sync = self._sync(c, _RESUME)

        await sync.fetch_issues_batched(make_repo(repo_id=1))

        (_, written), _ = sync._write_checkpoint.await_args
        assert written == _RESUME

    async def test_a_rate_limit_on_the_page_before_keeps_the_saved_place(self) -> None:
        """Reading on without a cursor starts a page early. A failure there must not store
        that earlier page, or each failed sync would step the place back towards page 1."""
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=failed_response("rate limited", status_code=429))
        place = {**_RESUME, "listing_resume_page": 4, "listing_resume_cursor": None}
        sync = self._sync(c, place)

        await sync.fetch_issues_batched(make_repo(repo_id=1))

        assert c.runtime.ds_call.await_args.kwargs["page"] == 3
        (_, written), _ = sync._write_checkpoint.await_args
        assert written == place

    async def test_a_rolling_window_saves_its_name_with_the_place(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _rolling("last_90_days")
        recent = [_issue(number=n) for n in range(100)]
        for issue in recent:  # inside the window
            issue.updated_at = issue.created_at = datetime.now(timezone.utc)
        first = ok_response(recent)
        first.next_cursor = "cursor-2"
        c.runtime.ds_call = AsyncMock(side_effect=[first, failed_response("rate limited", status_code=429)])
        sync = self._sync(c, {})

        await sync.fetch_issues_batched(make_repo(repo_id=1))

        (_, written), _ = sync._write_checkpoint.await_args
        assert written["listing_resume_window"] == "last_90_days"
        assert written["listing_resume_since"] is not None

    async def test_a_rolling_window_that_moved_on_reads_on_with_its_saved_start(self) -> None:
        """"Last 90 days" starts later on every sync. The interrupted listing reads on
        with the start it began with, or it would begin again from page 1 every sync."""
        c = make_mock_connector()
        c.sync_filters = _rolling("last_90_days")
        c.runtime.ds_call = AsyncMock(return_value=failed_response("rate limited", status_code=429))
        saved_since = 1_780_000_000_000
        place = {**_RESUME, "listing_resume_since": saved_since, "listing_resume_window": "last_90_days"}
        sync = self._sync(c, place)

        await sync.fetch_issues_batched(make_repo(repo_id=1))

        kwargs = c.runtime.ds_call.await_args.kwargs
        assert (kwargs["page"], kwargs["after"]) == (2, "cursor-2")
        assert kwargs["since"] == datetime.fromtimestamp(saved_since / 1000, tz=timezone.utc)
        (_, written), _ = sync._write_checkpoint.await_args
        assert written == place

    async def test_a_place_saved_for_another_rolling_window_is_not_used(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _rolling("last_90_days")
        c.runtime.ds_call = AsyncMock(return_value=ok_response([]))
        sync = self._sync(c, {**_RESUME, "listing_resume_since": 1_780_000_000_000,
                              "listing_resume_window": "last_30_days"})

        await sync.fetch_issues_batched(make_repo(repo_id=1))

        kwargs = c.runtime.ds_call.await_args.kwargs
        assert (kwargs["page"], kwargs["after"]) == (1, None)


class TestProcessIssueToTicket:
    async def test_maps_fields_and_marks_new(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        issue = _issue(number=7, title="Crash on startup")

        sync = IssuesSync(c)
        ru = await sync._process_issue_to_ticket(repo, issue)

        assert ru is not None
        assert ru.is_new is True
        assert ru.record.external_record_id == "42/issues/7"
        assert ru.record.external_record_group_id == "42-work-items"
        assert ru.record.labels == ["bug"]
        assert ru.record.assignee_source_id == ["801"]
        assert ru.record.status == "OPEN"
        assert ru.record.milestone is None

    async def test_milestone_title_is_read_off_the_listing_payload(self) -> None:
        """The /issues listing carries the milestone object, so no extra call."""
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        issue = _issue(number=7, milestone={"title": "Airflow 3.5.0", "state": "open"})

        ru = await IssuesSync(c)._process_issue_to_ticket(repo, issue)

        assert ru is not None
        assert ru.record.milestone == "Airflow 3.5.0"

    async def test_a_malformed_milestone_is_left_out(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        issue = _issue(number=7, milestone={"title": "   "})

        ru = await IssuesSync(c)._process_issue_to_ticket(repo, issue)

        assert ru is not None
        assert ru.record.milestone is None

    async def test_a_closed_issue_keeps_its_close_date(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        sync = IssuesSync(c)

        closed = await sync._process_issue_to_ticket(repo, _issue(number=7, state="closed", state_reason="completed"))
        still_open = await sync._process_issue_to_ticket(repo, _issue(number=8))

        assert closed.record.resolved_at == int(datetime(2024, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)
        assert still_open.record.resolved_at is None

    async def test_populates_people_and_type_fields(self) -> None:
        """These all exist on TicketRecord and were being left empty, so a
        ticket carried no author, no assignee name and no type."""
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        issue = _issue(number=7, issue_type="Bug")

        sync = IssuesSync(c)
        ru = await sync._process_issue_to_ticket(repo, issue)

        assert ru.record.type == "BUG"
        assert ru.record.creator_name == "reporter-bob"
        assert ru.record.reporter_name == "reporter-bob"
        # Numeric ids, not logins — AppUser.source_user_id is the numeric
        # GitHub id and these fields exist to join against it.
        assert ru.record.reporter_source_id == "901"
        assert ru.record.assignee_source_id == ["801"]
        assert ru.record.assignee == "alice"
        # GitHub exposes logins, not emails; the flag marks the ids as identity.
        assert ru.record.is_email_hidden is True
        assert ru.record.creator_source_timestamp is not None

    async def test_emails_resolved_from_bound_app_users(self) -> None:
        """GitHub never exposes other users' emails, but user sync bound some
        principals to PipesHub identities — those emails must reach the ticket."""
        c = make_mock_connector()
        c.data_entities_processor.get_all_app_users.return_value = [
            SimpleNamespace(source_user_id="901", email="bob@corp.com"),
            SimpleNamespace(source_user_id="801", email="alice@corp.com"),
        ]

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), _issue(number=7))

        assert ru.record.creator_email == "bob@corp.com"
        assert ru.record.reporter_email == "bob@corp.com"
        assert ru.record.assignee_email == "alice@corp.com"

    async def test_multiple_assignees_keep_a_coherent_primary_and_every_id(self) -> None:
        """GitHub allows up to 10 assignees; TicketRecord.assignee_email is
        single-valued and the processor feeds it to a user lookup to build the
        ASSIGNED_TO edge. A joined string would match no user and lose the edge
        entirely, so the paired fields carry GitHub's primary (first) assignee
        and the list field carries everyone."""
        c = make_mock_connector()
        c.data_entities_processor.get_all_app_users.return_value = [
            SimpleNamespace(source_user_id="801", email="alice@corp.com"),
            SimpleNamespace(source_user_id="802", email="carol@corp.com"),
        ]
        issue = _issue(number=7)
        issue.assignees = [
            SimpleNamespace(login="alice", id=801),
            SimpleNamespace(login="carol", id=802),
        ]

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert ru.record.assignee == "alice"
        assert ru.record.assignee_email == "alice@corp.com"
        assert ru.record.assignee_source_id == ["801", "802"]

    async def test_primary_assignee_without_an_email_does_not_borrow_a_co_assignees(self) -> None:
        """Name and email must describe the same person: an unresolved primary
        leaves the email empty rather than pairing 'alice' with carol's address."""
        c = make_mock_connector()
        c.data_entities_processor.get_all_app_users.return_value = [
            SimpleNamespace(source_user_id="802", email="carol@corp.com"),
        ]
        issue = _issue(number=7)
        issue.assignees = [
            SimpleNamespace(login="alice", id=801),
            SimpleNamespace(login="carol", id=802),
        ]

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert ru.record.assignee == "alice"
        assert ru.record.assignee_email is None
        assert ru.record.assignee_source_id == ["801", "802"]

    async def test_unbound_users_leave_emails_empty(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.get_all_app_users.return_value = []

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), _issue(number=7))

        assert ru.record.creator_email is None
        assert ru.record.assignee_email is None

    async def test_sub_issue_links_to_its_parent_in_the_same_repo(self) -> None:
        """parent_issue_url is on the payload (via raw_data — no extra API
        call); same-repo parents convert to the repo-id-keyed external id
        without any lookup."""
        c = make_mock_connector()
        repo = make_repo(repo_id=42, owner_login="acme", name="widgets")
        issue = _issue(
            number=7,
            parent_issue_url="https://api.github.com/repos/acme/widgets/issues/3",
        )

        sync = IssuesSync(c)
        ru = await sync._process_issue_to_ticket(repo, issue)

        assert ru.record.parent_external_record_id == "42/issues/3"
        assert ru.record.parent_record_type == "TICKET"
        # No explicit issue type -> the sub-issue marker becomes the type.
        assert ru.record.type == "SUBTASK"
        c.runtime.ds_call.assert_not_awaited()

    async def test_cross_repo_parent_resolves_via_one_cached_lookup(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=42, owner_login="acme", name="widgets")
        c.runtime.ds_call.return_value = ok_response(SimpleNamespace(id=99))
        url = "https://api.github.com/repos/acme/tracker/issues/5"

        sync = IssuesSync(c)
        ru1 = await sync._process_issue_to_ticket(repo, _issue(number=7, parent_issue_url=url))
        ru2 = await sync._process_issue_to_ticket(repo, _issue(number=8, parent_issue_url=url))

        assert ru1.record.parent_external_record_id == "99/issues/5"
        assert ru2.record.parent_external_record_id == "99/issues/5"
        c.runtime.ds_call.assert_awaited_once()

    async def test_unresolvable_parent_repo_degrades_to_no_link(self) -> None:
        """A failed lookup is cached too — an unreachable parent repo must cost
        one call per sync, not one per sub-issue, and must not fail the ticket."""
        c = make_mock_connector()
        repo = make_repo(repo_id=42, owner_login="acme", name="widgets")
        c.runtime.ds_call.return_value = failed_response("404 not found")
        url = "https://api.github.com/repos/acme/gone/issues/5"

        sync = IssuesSync(c)
        ru1 = await sync._process_issue_to_ticket(repo, _issue(number=7, parent_issue_url=url))
        ru2 = await sync._process_issue_to_ticket(repo, _issue(number=8, parent_issue_url=url))

        assert ru1.record.parent_external_record_id is None
        assert ru2.record.parent_external_record_id is None
        c.runtime.ds_call.assert_awaited_once()

    async def test_priority_from_inline_issue_field(self) -> None:
        """issue_field_values arrives inlined on the listing payload (additive,
        not version-gated — verified live), so the structured Priority costs
        zero extra calls. It is the ONLY priority source — labels are not
        interpreted."""
        c = make_mock_connector()
        issue = _issue(number=7, field_priority="High")
        issue.labels = [SimpleNamespace(name="low")]  # must NOT influence priority

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert ru.record.priority == "HIGH"
        c.runtime.ds_call.assert_not_awaited()

    async def test_unrecognised_field_option_is_preserved_verbatim(self) -> None:
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, field_priority="Someday"),
        )
        assert ru.record.priority == "Someday"

    async def test_priority_labels_are_not_interpreted(self) -> None:
        """No issue field -> no priority, even when a label looks like one."""
        c = make_mock_connector()
        issue = _issue(number=7)
        issue.labels = [SimpleNamespace(name="priority: high")]

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert ru.record.priority is None

    async def test_no_dependencies_costs_zero_calls(self) -> None:
        """issue_dependencies_summary on the listing payload is the free gate:
        an issue with zero counts must trigger no dependency calls."""
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, blocked_by=0, blocking=0),
        )
        assert ru.record.related_external_records == []
        c.runtime.ds_call.assert_not_awaited()

    async def test_blocked_by_side_is_not_fetched(self) -> None:
        """GitHub reports one dependency from both ends. Reading only the
        blocker's side keeps it to one edge per user-visible link (and one
        call): the blocked issue emits nothing and pays nothing."""
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_blocked_by": ok_response([
                {"number": 2, "title": "Fix user syncing", "repository": {"id": 42}},
            ]),
        })

        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=5, blocked_by=1, blocking=0),
        )

        assert ru.record.related_external_records == []
        c.runtime.ds_call.assert_not_awaited()

    async def test_blocking_becomes_blocks_link_with_cross_repo_target(self) -> None:
        """The dependency payload embeds repository.id, so a cross-repo target
        maps to its own repo id with no extra lookup."""
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_blocking": ok_response([
                {"number": 9, "title": "Downstream", "repository": {"id": 777}},
            ]),
        })

        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=2, blocked_by=0, blocking=1),
        )

        link = ru.record.related_external_records[0]
        assert link.external_record_id == "777/issues/9"
        assert link.relation_type.value == "BLOCKS"
        assert link.record_name is None  # another repository's title is not copied

    async def test_blocking_only_closed_issues_is_still_read(self) -> None:
        """``blocking`` counts open blocked issues only; ``total_blocking`` counts open and closed
        (GitHub's GraphQL schema, IssueDependenciesSummary.totalBlocking). An issue that blocks only
        closed issues still has its links read."""
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_blocking": ok_response([{"number": 1, "title": "Done", "repository": {"id": 42}}]),
        })
        related = await IssuesSync(c)._related_from_dependencies(
            make_repo(repo_id=42), 2, {"blocked_by": 0, "total_blocked_by": 0, "blocking": 0, "total_blocking": 1}
        )
        assert [r.external_record_id for r in related] == ["42/issues/1"]

    async def test_blocking_link_in_same_repo_keeps_the_title(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_blocking": ok_response([
                {"number": 9, "title": "Downstream", "repository": {"id": 42}},
                {"number": 10, "title": "By url", "repository_url": "https://api.github.com/repos/acme/widgets"},
                {"number": 11, "title": "Other url", "repository_url": "https://api.github.com/repos/acme/other"},
                {"number": 12, "title": "Unknown repository"},
            ]),
        })

        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=2, blocked_by=0, blocking=1),
        )

        assert [r.record_name for r in ru.record.related_external_records] == ["Downstream", "By url", None, None]

    async def test_dependency_fetch_failure_does_not_fail_the_ticket(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {})  # everything unmocked -> failed

        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=5, blocked_by=1, blocking=1),
        )

        assert ru is not None
        assert ru.record.related_external_records is None  # links left as stored

    async def test_body_mentions_become_links(self) -> None:
        """An issue's title and body are scanned for links as a pull request's are."""
        c = make_mock_connector()
        issue = _issue(number=7, blocked_by=0, blocking=0, title="Follow-up to OPS-12")
        issue.body = "Seen in https://acme.atlassian.net/browse/ENG-42 and https://drive.google.com/file/d/abc123/view"

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert ru.record.related_external_records == mentions_in(issue.title, issue.body)
        assert {r.issue_key for r in ru.record.related_external_records if r.issue_key} == {"OPS-12"}

    async def test_template_comments_and_code_link_nothing(self) -> None:
        """An issue template's example links and a pasted log are not the author's mentions."""
        c = make_mock_connector()
        issue = _issue(number=7, blocked_by=0, blocking=0)
        issue.body = (
            "<!-- e.g. https://github.com/acme/api/issues/1 or PROJ-123 -->\n"
            "```\nERROR at https://github.com/acme/api/issues/12 SHA-256\n```\n"
            "Seen with `ISO-8601` dates in OPS-12"
        )

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert [(r.weburl, r.issue_key) for r in ru.record.related_external_records] == [(None, "OPS-12")]

    async def test_mentions_follow_the_dependency_links(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_blocking": ok_response([{"number": 9, "title": "Downstream", "repository": {"id": 42}}]),
        })
        issue = _issue(number=2, blocked_by=0, blocking=1)
        issue.body = "Tracked in OPS-12"

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert [(r.relation_type.value, r.external_record_id) for r in ru.record.related_external_records] == [
            ("BLOCKS", "42/issues/9"), ("LINKED_TO", "OPS-12"),
        ]

    async def test_unread_dependencies_keep_every_stored_link(self) -> None:
        """Links are replaced as a whole, so mentions alone would drop the stored dependency links."""
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {})
        issue = _issue(number=5, blocked_by=1, blocking=1)
        issue.body = "Tracked in OPS-12"

        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert ru.record.related_external_records is None

    async def test_custom_issue_type_is_preserved_verbatim(self) -> None:
        """Issue types are org-defined; dropping an unrecognised one loses more
        than not normalising it."""
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, issue_type="Spike"),
        )
        assert ru.record.type == "Spike"

    @pytest.mark.parametrize(("state", "reason", "expected"), [
        ("open", None, "OPEN"),
        ("reopened", None, "REOPENED"),
        ("closed", "completed", "DONE"),
        ("closed", "not_planned", "CANCELLED"),
        ("closed", "duplicate", "CANCELLED"),
        ("closed", None, "DONE"),
    ])
    async def test_state_reason_distinguishes_done_from_abandoned(
        self, state: str, reason: str | None, expected: str,
    ) -> None:
        """GitHub only has open/closed; without state_reason, work that was
        finished and work that was abandoned look identical."""
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, state=state, state_reason=reason),
        )
        assert ru.record.status == expected

    @pytest.mark.parametrize(("state", "reason", "expected"), [
        ("open", None, StateCategory.OPEN),
        ("open", "reopened", StateCategory.OPEN),
        ("reopened", None, StateCategory.OPEN),
        ("closed", "completed", StateCategory.DONE),
        ("closed", "not_planned", StateCategory.CANCELLED),
        ("closed", "duplicate", StateCategory.CANCELLED),
        ("closed", None, None),
        ("closed", "some_future_reason", None),
    ])
    async def test_state_reason_is_the_sources_category(
        self, state: str, reason: str | None, expected: StateCategory | None,
    ) -> None:
        """The close reason is GitHub's own category; a closed issue with no reason
        GitHub names is left to the normalised status."""
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, state=state, state_reason=reason),
        )
        assert ru.record.state_category == expected

    @pytest.mark.parametrize(("state", "reason", "expected_status", "expected_source"), [
        ("open", None, "OPEN", "Open"),
        # GitHub's states are only open and closed: a reopened issue is open with the reason "reopened".
        ("open", "reopened", "REOPENED", "Reopened"),
        ("closed", "completed", "DONE", "Closed as completed"),
        ("closed", "not_planned", "CANCELLED", "Closed as not planned"),
        ("closed", "duplicate", "CANCELLED", "Closed as duplicate"),
        ("closed", None, "DONE", "Closed"),
        ("closed", "some_future_reason", "DONE", "Closed as some future reason"),
    ])
    async def test_the_close_reason_is_kept_in_githubs_words(
        self, state: str, reason: str | None, expected_status: str, expected_source: str,
    ) -> None:
        """The normalised status folds not planned and duplicate into CANCELLED; source_status keeps which one, so
        a question about duplicates can be answered."""
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, state=state, state_reason=reason),
        )
        assert ru.record.status == expected_status
        assert ru.record.source_status == expected_source
        assert ru.record.to_arango_record()["sourceStatus"] == expected_source

    async def test_the_issue_author_is_its_author_by_github_id(self) -> None:
        """GitHub calls whoever opened an issue its author; a question about issues someone authored must find it."""
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), _issue(number=7))

        links = {(link.edge_type.value, link.source_id) for link in person_links(ru.record)}
        assert ("AUTHORED_BY", "901") in links
        assert ("REPORTED_BY", "901") in links
        assert ("ASSIGNED_TO", "801") in links

    async def test_a_bot_that_opened_an_issue_is_not_its_author(self) -> None:
        c = make_mock_connector()
        issue = _issue(number=7)
        issue.user = SimpleNamespace(login="dependabot[bot]", id=49699333, type="Bot")
        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=42), issue)

        assert not [link for link in person_links(ru.record) if link.edge_type.value == "AUTHORED_BY"]

    async def test_a_closed_issue_without_a_reason_is_stored_as_done(self) -> None:
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, state="closed"),
        )
        assert ru.record.to_arango_record()["stateCategory"] == "done"

    async def test_does_not_look_up_the_existing_record(self) -> None:
        """Identity and versioning belong to the processor: _process_record
        queries the same (connector_id, external_record_id) key and overwrites
        record.id with what it finds. Doing it here too cost one Neo4j
        transaction per issue — ~0.68s each, ~33 minutes on a 3k-item repo —
        to produce an id that gets discarded."""
        c = make_mock_connector()
        c.tx_store.get_record_by_external_id = AsyncMock(
            return_value=SimpleNamespace(id="rec-existing", record_name="Old Title")
        )

        ru = await IssuesSync(c)._process_issue_to_ticket(
            make_repo(repo_id=42), _issue(number=7, title="New Title"),
        )

        assert ru is not None
        c.tx_store.get_record_by_external_id.assert_not_awaited()
        # The stable key the processor resolves identity by.
        assert ru.record.external_record_id == "42/issues/7"
        # Left at 0 so the processor derives it from external_revision_id.
        assert ru.record.version == 0


class TestParseRepoIdAndNumber:
    def test_round_trip(self) -> None:
        c = make_mock_connector()
        sync = IssuesSync(c)
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
        )
        assert sync.parse_repo_id_and_number_from_record(record) == (42, 7)

    def test_missing_group_id_returns_none(self) -> None:
        c = make_mock_connector()
        sync = IssuesSync(c)
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7",
        )
        assert sync.parse_repo_id_and_number_from_record(record) is None


class TestReindexCheck:
    async def test_unchanged_revision_returns_none(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        issue = _issue(number=7)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(repo),
            "get_issue": ok_response(issue),
        })
        sync = IssuesSync(c)
        unchanged_rev = str(epoch_ms_or_now(issue.updated_at))
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
            external_revision_id=unchanged_rev,
        )

        result = await sync.check_and_fetch_updated_ticket_for_reindex(record)
        assert result is None

    async def test_changed_revision_returns_fresh_record(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        issue = _issue(number=7, title="Updated title")
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(repo),
            "get_issue": ok_response(issue),
        })
        sync = IssuesSync(c)
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
            external_revision_id="stale-rev",
        )

        result = await sync.check_and_fetch_updated_ticket_for_reindex(record)
        assert result is not None
        fresh_record, _perms = result
        assert fresh_record.record_name == "Updated title"

    async def test_malformed_external_ids_returns_none(self) -> None:
        c = make_mock_connector()
        sync = IssuesSync(c)
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="not-a-number",
        )
        result = await sync.check_and_fetch_updated_ticket_for_reindex(record)
        assert result is None

    async def test_repo_lookup_failure_returns_none(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {"get_repo_by_id": failed_response("404")})
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
        )
        assert await IssuesSync(c).check_and_fetch_updated_ticket_for_reindex(record) is None

    async def test_a_transferred_issue_is_not_reindexed_from_its_new_repository(self) -> None:
        c = make_mock_connector()
        moved = _issue(number=3, title="Private report")
        moved.html_url = "https://github.com/acme/security/issues/3"
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(make_repo(repo_id=42)),
            "get_issue": ok_response(moved),
        })
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
            external_revision_id="stale-rev",
        )
        assert await IssuesSync(c).check_and_fetch_updated_ticket_for_reindex(record) is REINDEX_SKIP

    async def test_a_failed_confirming_lookup_skips_the_reindex_without_raising(self) -> None:
        c = make_mock_connector()
        moved = _issue(number=7, title="Crash")
        moved.html_url = "https://github.com/acme/renamed/issues/7"
        lookups = iter([ok_response(make_repo(repo_id=42)), failed_response("down", status_code=503)])

        def _call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.get_repo_by_id:
                return next(lookups)
            return ok_response(moved)

        c.runtime.ds_call.side_effect = _call
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
            external_revision_id="stale-rev",
        )
        assert await IssuesSync(c).check_and_fetch_updated_ticket_for_reindex(record) is REINDEX_SKIP

    async def test_a_reindex_maps_the_confirmed_issue_not_the_first_answer(self) -> None:
        c = make_mock_connector()
        stranger = _issue(number=7, title="Stranger secret")
        stranger.html_url = "https://github.com/acme/elsewhere/issues/7"
        ours = _issue(number=7, title="Our crash")
        fresh = make_repo(repo_id=42)
        lookups = iter([make_repo(repo_id=42, name="old-name"), fresh])
        issues = iter([stranger, ours])

        def _call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.get_repo_by_id:
                return ok_response(next(lookups))
            return ok_response(next(issues))

        c.runtime.ds_call.side_effect = _call
        sync = IssuesSync(c)
        sync._process_issue_to_ticket = AsyncMock(return_value=None)
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
            external_revision_id="stale-rev",
        )
        await sync.check_and_fetch_updated_ticket_for_reindex(record)
        sync._process_issue_to_ticket.assert_awaited_once_with(fresh, ours)

    async def test_issue_lookup_failure_returns_none(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(make_repo(repo_id=42)),
            "get_issue": failed_response("404"),
        })
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
        )
        assert await IssuesSync(c).check_and_fetch_updated_ticket_for_reindex(record) is None


class TestIndexingFlags:
    async def test_attachments_follow_indexing_flag(self) -> None:
        """The ticket is stamped here; the attachment is stamped inside the
        real comments helper (single construction point, so the stream-time
        comment-attachment path is covered too)."""
        from app.connectors.sources.github_teams.comments import CommentsHelper

        c = make_mock_connector()
        c.indexing_filters = SimpleNamespace(is_enabled=lambda _key: False)
        c.issues._issues_indexing_enabled = lambda: False
        c.comments = CommentsHelper(c)
        c.comments.clean_github_content = AsyncMock(return_value=("", [
            {"type": "pdf", "href": "https://github.com/user-attachments/files/1/x.pdf", "filename": "x.pdf"},
        ]))

        updates, _ = await IssuesSync(c)._build_issue_records(make_repo(repo_id=1), [_issue(number=1)])

        assert updates[0].record.indexing_status == "AUTO_INDEX_OFF"
        attachment_updates = updates[1:]
        assert attachment_updates
        assert all(u.record.indexing_status == "AUTO_INDEX_OFF" for u in attachment_updates)

    async def test_processing_error_skips_the_issue(self) -> None:
        c = make_mock_connector()

        class _BadIssue:
            number = 9
            html_url = "https://github.com/acme/widgets/issues/9"

            @property
            def title(self) -> str:
                raise RuntimeError("bad title")

        updates, _ = await IssuesSync(c)._build_issue_records(make_repo(repo_id=1), [_BadIssue()])
        assert updates == []


class TestBlockingLinksReadFailure:
    """A failed read of an issue's blocking links must not delete the stored links, nor
    let the checkpoint move past the issue: the next sync reads it again."""

    def _sync(self, c: object, blocking_response: object) -> IssuesSync:
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issues": ok_response([_issue(number=10, blocking=1), _issue(number=11)]),
            "list_issue_blocking": blocking_response,
        })
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        c.issue_reconciler.source_total = AsyncMock(return_value=2)
        c.issue_reconciler.reconcile = AsyncMock(return_value=(2, 11))
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()
        return sync

    @staticmethod
    def _saved(c: object) -> dict[str, object]:
        (sent,), _ = c.data_entities_processor.on_new_records.await_args
        return {r.external_record_id: r.related_external_records for r, _ in sent}

    async def test_failed_read_keeps_links_and_marks_the_run_incomplete(self) -> None:
        c = make_mock_connector()
        sync = self._sync(c, failed_response("503"))

        assert await sync.fetch_issues_batched(make_repo(repo_id=1007)) is False

        saved = self._saved(c)
        # Left as stored (links and update time), so the next listing and the removed-issue check read it again;
        # the rest of the repository's issues still sync.
        assert "1007/issues/10" not in saved
        assert saved["1007/issues/11"] == []
        writes = [call.args[1] for call in sync._write_checkpoint.await_args_list]
        assert not any("last_sync_time" in w for w in writes), "the watermark moved past the issue"

    async def test_successful_read_writes_the_links(self) -> None:
        c = make_mock_connector()
        sync = self._sync(c, ok_response([{"number": 9, "title": "T", "repository": {"id": 1007}}]))

        assert await sync.fetch_issues_batched(make_repo(repo_id=1007)) is True

        assert [r.external_record_id for r in self._saved(c)["1007/issues/10"]] == ["1007/issues/9"]
        (_group, written), _ = sync._write_checkpoint.await_args
        assert "last_sync_time" in written

    async def test_issue_that_blocks_nothing_costs_no_call(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock()
        assert await IssuesSync(c)._related_from_dependencies(
            make_repo(repo_id=1007), 11, {"blocking": 0, "total_blocking": 0}
        ) == []
        c.runtime.ds_call.assert_not_awaited()

    async def test_missed_issue_with_unread_links_reports_not_ok(self) -> None:
        """The reconciler's re-read of a missed issue fails the same way, so the sweep is not ok."""
        c = make_mock_connector()
        sync = self._sync(c, failed_response("503"))
        c.data_entities_processor.on_new_records = AsyncMock()

        assert await sync._store_missed_issues(make_repo(repo_id=1007), [_issue(number=10, blocking=1)]) is False
        saved = [r for call in c.data_entities_processor.on_new_records.await_args_list for r in call.args[0]]
        assert saved == [], "a missed issue saved with unread links would count as current and not be read again"


class TestRelatedAndParentEdges:
    async def test_blocking_list_failure_response_degrades(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_blocking": failed_response("403"),
        })
        related = await IssuesSync(c)._related_from_dependencies(
            make_repo(repo_id=42), 2, {"blocking": 1}
        )
        assert related is None  # None, not []: the stored links are kept

    async def test_blocking_list_exception_degrades(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(side_effect=RuntimeError("timeout"))
        related = await IssuesSync(c)._related_from_dependencies(
            make_repo(repo_id=42), 2, {"blocking": 1}
        )
        assert related is None

    async def test_non_dict_dependency_items_are_skipped(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "list_issue_blocking": ok_response(["nope", {"title": "no number"}]),
        })
        related = await IssuesSync(c)._related_from_dependencies(
            make_repo(repo_id=42), 2, {"blocking": 1}
        )
        assert related == []

    async def test_unrecognised_parent_url_returns_none(self) -> None:
        sync = IssuesSync(make_mock_connector())
        assert await sync._parent_ticket_external_id(make_repo(repo_id=1), "not-a-url") is None


class TestProcessNewRecordsAndCheckpoints:
    async def test_empty_batch_is_success(self) -> None:
        assert await IssuesSync(make_mock_connector()).process_new_records([]) is True

    async def test_persist_failure_returns_false(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.on_new_records = AsyncMock(side_effect=RuntimeError("db"))
        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=1), _issue(number=1))
        assert await IssuesSync(c).process_new_records([ru]) is False

    async def test_watermarks_accumulate_per_group(self) -> None:
        c = make_mock_connector()
        ru = await IssuesSync(c)._process_issue_to_ticket(make_repo(repo_id=1), _issue(number=1))
        marks: dict[str, int] = {}
        assert await IssuesSync(c).process_new_records([ru], marks) is True
        assert "1-work-items" in marks

    async def test_checkpoint_read_failure_returns_none(self) -> None:
        c = make_mock_connector()
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=RuntimeError("missing"))
        assert await IssuesSync(c)._get_sync_checkpoint("1-work-items") is None

    def test_malformed_group_id_parse_returns_none(self) -> None:
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="not-int", external_record_group_id="abc-work-items",
        )
        assert IssuesSync(make_mock_connector()).parse_repo_id_and_number_from_record(record) is None


class TestBuildTicketBlocks:
    async def test_builds_description_and_comments(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=42)
        issue = _issue(number=7, title="Crash")
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(repo),
            "get_issue": ok_response(issue),
        })
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")
        c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="Crash", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
            weburl="https://github.com/acme/widgets/issues/7",
        )

        payload = await IssuesSync(c).build_ticket_blocks(record)

        assert b"Crash" in payload
        c.comments.build_issue_comment_blocks.assert_awaited_once()

    @staticmethod
    def _record() -> TicketRecord:
        return TicketRecord(
            id="r1", org_id="org-1", record_name="Crash", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
        )

    async def test_a_transferred_issue_is_not_served_as_this_record(self) -> None:
        """GitHub answers 301 for a transferred issue and the client follows it, so the
        answer is the new (possibly private) repository's issue."""
        c = make_mock_connector()
        moved = _issue(number=3, title="Private report")
        moved.html_url = "https://github.com/acme/security/issues/3"
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(make_repo(repo_id=42)),
            "get_issue": ok_response(moved),
        })
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")

        with pytest.raises(HTTPException) as exc:
            await IssuesSync(c).build_ticket_blocks(self._record())

        assert exc.value.status_code == HttpStatusCode.NOT_FOUND.value
        c.comments.embed_images_as_base64.assert_not_awaited()
        c.runtime.forget_repo_lookup.assert_awaited_once_with(42)

    async def test_a_repository_renamed_since_the_cached_lookup_is_not_taken_for_a_transfer(self) -> None:
        c = make_mock_connector()
        issue = _issue(number=7, title="Crash")  # html_url under acme/widgets, the new name
        lookups = iter([make_repo(repo_id=42, name="old-name"), make_repo(repo_id=42)])

        def _call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.get_repo_by_id:
                return ok_response(next(lookups))
            return ok_response(issue)

        c.runtime.ds_call.side_effect = _call
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")
        c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))

        assert b"Crash" in await IssuesSync(c).build_ticket_blocks(self._record())
        c.runtime.forget_repo_lookup.assert_awaited_once_with(42)

    async def test_a_rename_between_the_issue_fetch_and_the_lookup_is_not_a_transfer(self) -> None:
        """Cached as old-name, the issue answers under widgets, then the repository is renamed
        to newest before the confirming lookup: the issue is fetched again under newest."""
        c = make_mock_connector()
        under_widgets = _issue(number=7, title="Crash")
        under_newest = _issue(number=7, title="Crash")
        under_newest.html_url = "https://github.com/acme/newest/issues/7"
        lookups = iter([make_repo(repo_id=42, name="old-name"), make_repo(repo_id=42, name="newest")])
        issues = iter([under_widgets, under_newest])

        def _call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.get_repo_by_id:
                return ok_response(next(lookups))
            return ok_response(next(issues))

        c.runtime.ds_call.side_effect = _call
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")
        c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))

        assert b"Crash" in await IssuesSync(c).build_ticket_blocks(self._record())

    async def test_content_comes_from_the_confirming_fetch_not_the_first_answer(self) -> None:
        """The cached old name now belongs to another repository whose issue 7 moved elsewhere: the first
        answer is a stranger's issue. Only the refetch under the fresh lookup is this record's."""
        c = make_mock_connector()
        stranger = _issue(number=7, title="Stranger secret")
        stranger.html_url = "https://github.com/acme/elsewhere/issues/7"
        ours = _issue(number=7, title="Our crash")  # under acme/widgets, the fresh name
        lookups = iter([make_repo(repo_id=42, name="old-name"), make_repo(repo_id=42)])
        issues = iter([stranger, ours])

        def _call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.get_repo_by_id:
                return ok_response(next(lookups))
            return ok_response(next(issues))

        c.runtime.ds_call.side_effect = _call
        c.comments.embed_images_as_base64 = AsyncMock(side_effect=lambda body, record: body)
        c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))

        out = await IssuesSync(c).build_ticket_blocks(self._record())
        assert b"Our crash" in out and b"Stranger" not in out

    async def test_a_failed_refetch_after_the_lookup_is_a_source_error_not_a_move(self) -> None:
        c = make_mock_connector()
        moved = _issue(number=7, title="Crash")
        moved.html_url = "https://github.com/acme/renamed/issues/7"
        issues = iter([ok_response(moved), failed_response("slow down", status_code=429)])

        def _call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.get_repo_by_id:
                return ok_response(make_repo(repo_id=42))
            return next(issues)

        c.runtime.ds_call.side_effect = _call
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")

        with pytest.raises(HTTPException) as exc:
            await IssuesSync(c).build_ticket_blocks(self._record())
        assert exc.value.status_code == 429

    async def test_an_issue_under_the_looked_up_repository_needs_no_second_lookup(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(make_repo(repo_id=42)),
            "get_issue": ok_response(_issue(number=7, title="Crash")),
        })
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")
        c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))

        assert b"Crash" in await IssuesSync(c).build_ticket_blocks(self._record())
        c.runtime.forget_repo_lookup.assert_not_awaited()

    async def test_a_failed_confirming_lookup_is_a_source_error_not_a_move(self) -> None:
        """A 429 on the fresh lookup must reach the consumer as a 429 to retry, not a 404."""
        c = make_mock_connector()
        moved = _issue(number=7, title="Crash")
        moved.html_url = "https://github.com/acme/renamed/issues/7"
        lookups = iter([ok_response(make_repo(repo_id=42)), failed_response("slow down", status_code=429)])

        def _call(method: object, *args: object, **kwargs: object) -> object:
            if method is c.data_source.get_repo_by_id:
                return next(lookups)
            return ok_response(moved)

        c.runtime.ds_call.side_effect = _call
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")

        with pytest.raises(HTTPException) as exc:
            await IssuesSync(c).build_ticket_blocks(self._record())
        assert exc.value.status_code == 429
        c.comments.embed_images_as_base64.assert_not_awaited()

    async def test_repo_resolve_failure_raises(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": failed_response("gone", status_code=HttpStatusCode.NOT_FOUND.value),
        })
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
        )
        with pytest.raises(HTTPException) as exc:
            await IssuesSync(c).build_ticket_blocks(record)
        assert exc.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_issue_fetch_failure_raises(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(make_repo(repo_id=42)),
            "get_issue": failed_response(
                "forbidden", status_code=HttpStatusCode.FORBIDDEN.value
            ),
        })
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
        )
        # A permission denial must not be reported as a deleted issue.
        with pytest.raises(HTTPException) as exc:
            await IssuesSync(c).build_ticket_blocks(record)
        assert exc.value.status_code == HttpStatusCode.FORBIDDEN.value

    async def test_missing_group_id_raises(self) -> None:
        record = TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7",
        )
        with pytest.raises(HTTPException) as exc:
            await IssuesSync(make_mock_connector()).build_ticket_blocks(record)
        assert exc.value.status_code == HttpStatusCode.BAD_REQUEST.value


class TestAppUserEmails:
    async def test_directory_failure_returns_empty_map(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.get_all_app_users = AsyncMock(side_effect=RuntimeError("db"))
        emails = await IssuesSync(c).get_app_user_emails()
        assert emails == {}


def _dispatch(c: object, mapping: dict[str, object]) -> object:
    by_identity = {getattr(c.data_source, name): response for name, response in mapping.items()}

    def _fn(method: object, *args: object, **kwargs: object) -> object:
        if method in by_identity:
            return by_identity[method]
        raise AssertionError(f"unmocked ds_call for {method!r}")

    return _fn
