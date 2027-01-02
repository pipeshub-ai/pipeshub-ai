"""Unit tests for github_teams PullRequestsSync.

Covers:
- process_pull_request: field mapping (labels, assignees, merge state,
  last_commit_sha) and external id construction.
- Merged PR status override ("merged" vs. raw pr.state).
- check_and_fetch_updated_pr_for_reindex: unchanged revision -> None; changed
  revision -> maps the full PR returned by ``get_pull``.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.core.registry.filters import Filter, FilterCollection, SyncFilterKey
from app.connectors.sources.github_teams.comments import CommentsHelper
from app.connectors.sources.github_teams.common.utils import (
    epoch_ms_or_now,
    resume_fields_to_clear,
)
from app.connectors.sources.github_teams.pull_requests import PullRequestsSync
from app.models.blocks import BlocksContainer
from app.models.entities import PullRequestRecord
from app.models.work_state import StateCategory
from tests.support.log_capture import assert_not_logged_mock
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


class _ListedPR(SimpleNamespace):
    """A PullRequest carrying only what the response already stored.

    ``raw_data`` raises because on a list-derived object it completes the
    object — ``GET /pulls/{n}`` per PR, the very call dropping ``get_pull`` was
    meant to remove. The stored payload is reached through ``_rawData``, which
    is what the completed reindex object exposes too.
    """

    @property
    def raw_data(self) -> dict:
        raise AssertionError(
            "raw_data completes a list-derived PR (one GET each); "
            "use listing_payload() to read the stored payload"
        )


def _pr(
    *, number: int = 1, title: str = "Add feature", state: str = "open", merged: bool = False,
    mergeable: bool | None = None, head_sha: str = "sha-head", full_payload: bool = False,
    milestone: dict | None = None,
) -> SimpleNamespace:
    """A PullRequest as the LIST endpoint returns it by default.

    `mergeable`/`merged_by` live only on the single-PR payload, so they are
    absent here unless ``full_payload`` says this object came from
    ``get_pull``. Deliberately no ``merged`` attribute: on a list-derived
    object reading it fires a per-PR fetch, so the code must use ``merged_at``.
    """
    raw: dict = {}
    if milestone is not None:
        raw["milestone"] = milestone
    if full_payload:
        raw["mergeable"] = mergeable
        raw["merged_by"] = {"login": "maintainer"} if merged else None
    return _ListedPR(
        number=number, title=title, state=state, _rawData=raw,
        merged_at=datetime(2024, 1, 2, tzinfo=timezone.utc) if merged else None,
        closed_at=datetime(2024, 1, 2, tzinfo=timezone.utc) if state == "closed" else None,
        labels=[SimpleNamespace(name="enhancement")],
        assignees=[SimpleNamespace(login="bob")],
        html_url=f"https://github.com/acme/widgets/pull/{number}",
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2024, 1, 3, tzinfo=timezone.utc),
        head=SimpleNamespace(sha=head_sha),
        body="pr body",
        user=SimpleNamespace(login="author-carol", id=701),
        requested_reviewers=[
            SimpleNamespace(login="rev-dave", id=702),
            SimpleNamespace(login="rev-erin", id=703),
        ],
    )


class TestFetchPrsBatched:
    """The PR listing replaced a get_pull per PR — 2,950 sequential calls on a
    busy repo. These pin the properties that make the replacement safe."""

    def _sync(self, c: object) -> PullRequestsSync:
        sync = PullRequestsSync(c)
        c.issues.process_new_records = AsyncMock(return_value=True)
        c.issues._get_sync_checkpoint = AsyncMock(return_value=None)
        c.issues._update_sync_checkpoint = AsyncMock()
        c.issues._read_checkpoint = AsyncMock(return_value={})
        c.issues._write_checkpoint = AsyncMock()
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        return sync

    async def test_pull_requests_turned_off_hide_every_record_without_failing(self) -> None:
        """GitHub answers 404 for the listing of a repository with pull requests turned off."""
        c = make_mock_connector()
        c.issue_reconciler.remove_all = AsyncMock()
        sync = self._sync(c)
        c.issues._read_checkpoint = AsyncMock(return_value={"last_sync_time": 5})
        repo = make_repo(repo_id=10)
        repo.has_pull_requests = False

        assert await sync.fetch_prs_batched(repo) is True

        c.issue_reconciler.remove_all.assert_awaited_once_with(repo, "10-pull-requests", "pull")
        c.runtime.ds_call.assert_not_called()
        # The watermark and any saved place go, so turning pull requests back on reads them all again.
        c.issues._write_checkpoint.assert_awaited_once_with(
            "10-pull-requests", {"last_sync_time": None, **resume_fields_to_clear(None)},
        )

    async def test_off_drops_the_watermark_even_when_the_removal_fails(self) -> None:
        """Turning pull requests back on before a good retry must still list every removed PR."""
        c = make_mock_connector()
        c.issue_reconciler.remove_all = AsyncMock(side_effect=RuntimeError("delete refused"))
        sync = self._sync(c)
        repo = make_repo(repo_id=10)
        repo.has_pull_requests = False

        with pytest.raises(RuntimeError):
            await sync.fetch_prs_batched(repo)

        c.issues._write_checkpoint.assert_awaited_once_with(
            "10-pull-requests", {"last_sync_time": None, **resume_fields_to_clear(None)},
        )

    async def test_off_drops_the_watermark_even_when_the_checkpoint_read_returned_nothing(self) -> None:
        """``_read_checkpoint`` turns a store error into ``{}``; the write must not depend on it,
        and sync-point writes merge, so every saved-place field is nulled too."""
        c = make_mock_connector()
        c.issue_reconciler.remove_all = AsyncMock()
        sync = self._sync(c)
        c.issues._read_checkpoint = AsyncMock(return_value={})
        repo = make_repo(repo_id=10)
        repo.has_pull_requests = False

        assert await sync.fetch_prs_batched(repo) is True

        written = c.issues._write_checkpoint.await_args.args[1]
        assert written["last_sync_time"] is None
        assert written.keys() > {"last_sync_time"}
        assert all(v is None for v in written.values())

    async def test_a_listing_404_with_pull_requests_on_still_fails(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Not Found", status_code=404))
        sync = self._sync(c)
        repo = make_repo(repo_id=10)
        repo.has_pull_requests = True

        assert await sync.fetch_prs_batched(repo) is False

    async def test_a_failure_past_the_first_page_saves_where_it_stopped(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(side_effect=[
            ok_response([_pr(number=n) for n in range(100)]),
            failed_response("rate limited", status_code=429),
        ])
        sync = self._sync(c)

        assert await sync.fetch_prs_batched(make_repo(repo_id=10)) is False

        group, written = c.issues._write_checkpoint.await_args.args
        assert group == "10-pull-requests"
        assert written["listing_resume_page"] == 2
        assert written["listing_resume_watermark"] > 0
        c.issues._update_sync_checkpoint.assert_not_awaited()

    async def test_a_sync_stopped_between_pages_keeps_its_place(self) -> None:
        """A restart while the next page waits out a rate limit reads on from that page."""
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(side_effect=[
            ok_response([_pr(number=n) for n in range(100)]),
            asyncio.CancelledError(),
        ])
        sync = self._sync(c)

        with pytest.raises(asyncio.CancelledError):
            await sync.fetch_prs_batched(make_repo(repo_id=10))

        group, written = c.issues._write_checkpoint.await_args.args
        assert group == "10-pull-requests"
        assert written["listing_resume_page"] == 2
        assert written["listing_resume_watermark"] > 0
        c.issues._update_sync_checkpoint.assert_not_awaited()

    async def test_the_next_sync_reads_on_from_the_saved_place(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_pr(number=7)]))
        sync = self._sync(c)
        saved = {"listing_resume_page": 3, "listing_resume_since": None,
                 "listing_resume_watermark": 9_999_999_999_999}
        c.issues._read_checkpoint = AsyncMock(return_value=saved)

        assert await sync.fetch_prs_batched(make_repo(repo_id=10)) is True

        # From the page before the saved one: a pull request removed from a page already
        # read would move a later one onto it.
        assert c.runtime.ds_call.await_args.kwargs["page"] == 2
        # The newest PR was on the pages read before the stop.
        c.issues._update_sync_checkpoint.assert_awaited_once_with("10-pull-requests", 9_999_999_999_999)
        _, cleared = c.issues._write_checkpoint.await_args.args
        assert set(cleared) >= set(saved) and all(v is None for v in cleared.values())

    async def test_a_rate_limit_on_the_page_before_keeps_the_saved_place(self) -> None:
        """Reading on starts a page early. A failure there must not store that earlier
        page, or each failed sync would step the place back towards page 1."""
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=failed_response("rate limited", status_code=429))
        sync = self._sync(c)
        c.issues._read_checkpoint = AsyncMock(return_value={
            "listing_resume_page": 3, "listing_resume_since": None,
            "listing_resume_watermark": 9_999_999_999_999})

        assert await sync.fetch_prs_batched(make_repo(repo_id=10)) is False

        assert c.runtime.ds_call.await_args.kwargs["page"] == 2
        _, written = c.issues._write_checkpoint.await_args.args
        assert written["listing_resume_page"] == 3

    async def test_a_place_read_back_without_its_null_fields_reads_on(self) -> None:
        """Neo4j drops a property set to null, so a place saved with no window comes back
        without its start."""
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_pr(number=7)]))
        sync = self._sync(c)
        c.issues._read_checkpoint = AsyncMock(return_value={
            "listing_resume_page": 3, "listing_resume_watermark": 9_999_999_999_999})

        assert await sync.fetch_prs_batched(make_repo(repo_id=10)) is True

        assert c.runtime.ds_call.await_args.kwargs["page"] == 2

    async def test_a_rolling_window_that_moved_on_reads_on_with_its_saved_start(self) -> None:
        c = make_mock_connector()
        c.sync_filters = FilterCollection(filters=[Filter(
            key=SyncFilterKey.MODIFIED.value, type="datetime", operator="last_90_days", value=None,
        )])
        c.runtime.ds_call = AsyncMock(return_value=failed_response("rate limited", status_code=429))
        sync = self._sync(c)
        saved = {"listing_resume_page": 3, "listing_resume_since": 1_780_000_000_000,
                 "listing_resume_watermark": 9_999_999_999_999, "listing_resume_window": "last_90_days"}
        c.issues._read_checkpoint = AsyncMock(return_value=saved)

        await sync.fetch_prs_batched(make_repo(repo_id=10))

        assert c.runtime.ds_call.await_args.kwargs["page"] == 2
        _, written = c.issues._write_checkpoint.await_args.args
        assert written == saved

    async def test_pages_until_short_page_and_never_fetches_a_single_pr(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        full_page = [_pr(number=n) for n in range(100)]
        c.runtime.ds_call = AsyncMock(side_effect=[
            ok_response(full_page),
            ok_response([_pr(number=101)]),   # short page -> stop
        ])
        sync = self._sync(c)

        await sync.fetch_prs_batched(repo)

        assert c.runtime.ds_call.await_count == 2
        methods = [call.args[0] for call in c.runtime.ds_call.await_args_list]
        assert all(m is c.data_source.list_pulls for m in methods)

    async def test_descending_order_stops_at_the_checkpoint(self) -> None:
        """/pulls has no `since`, so sort=updated&direction=desc plus an early
        break is what makes an incremental sync cheap: the first PR older than
        the watermark means every later one is older too."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        fresh = _pr(number=2)
        fresh.updated_at = datetime(2024, 6, 1, tzinfo=timezone.utc)
        stale = _pr(number=1)
        stale.updated_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        # The second call is the one `/issues` page that looks for comment-only changes.
        c.runtime.ds_call = AsyncMock(side_effect=[ok_response([fresh, stale]), ok_response([])])
        sync = self._sync(c)
        c.issues._get_sync_checkpoint = AsyncMock(
            return_value=int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        )

        await sync.fetch_prs_batched(repo)

        assert c.runtime.ds_call.await_count == 2  # stopped, did not page on
        assert c.runtime.ds_call.await_args_list[0].args[0] is c.data_source.list_pulls
        persisted = c.issues.process_new_records.call_args.args[0]
        assert [ru.record.external_record_id for ru in persisted] == ["10/pull/2"]

    async def test_sort_and_direction_are_requested(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        c.runtime.ds_call = AsyncMock(return_value=ok_response([]))
        await self._sync(c).fetch_prs_batched(repo)

        kwargs = c.runtime.ds_call.await_args.kwargs
        assert kwargs["sort"] == "updated"
        assert kwargs["direction"] == "desc"
        assert kwargs["state"] == "all"

    async def test_failed_page_does_not_advance_the_checkpoint(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        c.runtime.ds_call = AsyncMock(return_value=failed_response("500", status_code=500))
        sync = self._sync(c)

        await sync.fetch_prs_batched(repo)

        c.issues._update_sync_checkpoint.assert_not_awaited()

    async def test_persist_failure_stops_before_advancing_past_it(self) -> None:
        """Descending pages mean a later page is OLDER, so committing its
        watermark would jump the failure and those PRs would never return."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_pr(number=n) for n in range(100)]))
        sync = self._sync(c)
        c.issues.process_new_records = AsyncMock(return_value=False)

        await sync.fetch_prs_batched(repo)

        assert c.runtime.ds_call.await_count == 1
        c.issues._update_sync_checkpoint.assert_not_awaited()


class TestProcessPullRequest:
    async def test_populates_author_and_requested_reviewers(self) -> None:
        """creator_name/review_name exist on PullRequestRecord and were left
        empty, so a PR carried no author and no reviewers."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        sync = PullRequestsSync(c)
        ru = await sync.process_pull_request(repo, _pr(number=5))

        assert ru.record.creator_name == "author-carol"
        assert ru.record.review_name == ["rev-dave", "rev-erin"]

    async def test_people_are_linked_by_github_id_without_emails(self) -> None:
        """GitHub shows no emails, so a PR named by email only linked nobody on a connector without user sync: the
        author, assignees and requested reviewers are linked by their numeric GitHub id."""
        c = make_mock_connector()
        pr = _pr(number=5)
        pr.assignees = [SimpleNamespace(login="bob", id=704)]
        ru = await PullRequestsSync(c).process_pull_request(make_repo(repo_id=10), pr)

        links = {(link.edge_type.value, link.source_id, link.display_name) for link in person_links(ru.record)}
        assert links == {
            ("CREATED_BY", "701", "author-carol"), ("AUTHORED_BY", "701", "author-carol"),
            ("ASSIGNED_TO", "704", "bob"),
            ("REVIEWED_BY", "702", "rev-dave"), ("REVIEWED_BY", "703", "rev-erin"),
        }
        assert "authorPerson" not in ru.record.to_arango_record()

    async def test_a_known_email_rides_with_the_github_id(self) -> None:
        c = make_mock_connector()
        c.issues.get_app_user_emails = AsyncMock(return_value={"702": "dave@example.com"})
        ru = await PullRequestsSync(c).process_pull_request(make_repo(repo_id=10), _pr(number=5))

        dave = [link for link in person_links(ru.record) if link.source_id == "702"]
        assert [(link.edge_type.value, link.email) for link in dave] == [("REVIEWED_BY", "dave@example.com")]

    async def test_a_bot_author_or_reviewer_is_never_linked(self) -> None:
        c = make_mock_connector()
        pr = _pr(number=5)
        pr.user = SimpleNamespace(login="dependabot[bot]", id=49699333, type="Bot")
        pr.requested_reviewers = [SimpleNamespace(login="a-team-bot", id=705, type="Bot")]
        ru = await PullRequestsSync(c).process_pull_request(make_repo(repo_id=10), pr)

        assert [link for link in person_links(ru.record) if link.source_id in ("49699333", "705")] == []

    async def test_names_the_issues_and_addresses_in_its_text(self) -> None:
        """A PR is joined to the Jira issue its title names and the records its
        description links to, in whichever connector holds them."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        sync = PullRequestsSync(c)
        pr = _pr(number=5, title="PA-1844: fix the export")
        pr.body = "Follow-up of https://acme.atlassian.net/browse/PA-1718"
        ru = await sync.process_pull_request(repo, pr)

        related = ru.record.related_external_records
        assert [r.weburl for r in related if r.weburl] == ["https://acme.atlassian.net/browse/PA-1718"]
        assert [r.issue_key for r in related if r.issue_key] == ["PA-1844"]

    async def test_milestone_title_is_read_off_the_listing_payload(self) -> None:
        """The /pulls listing carries the milestone object, so no extra call."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        pr = _pr(number=5, milestone={"title": "Airflow 3.5.0", "state": "open"})

        ru = await PullRequestsSync(c).process_pull_request(repo, pr)

        assert ru is not None
        assert ru.record.milestone == "Airflow 3.5.0"

    @pytest.mark.parametrize(("raw", "draft", "teams"), [
        ({"draft": True, "requested_teams": [{"id": 1, "name": "Web Platform", "slug": "web-platform"},
                                             {"id": 2, "slug": "sec"}]}, True, ["Web Platform", "sec"]),
        ({"draft": False, "requested_teams": []}, False, []),
        # A payload without them (an older shape, a stand-in) leaves both unknown, never FALSE or no team.
        ({}, None, None),
        ({"draft": "yes", "requested_teams": "web"}, None, None),
    ])
    async def test_draft_and_requested_teams_are_read_off_the_listing_payload(
            self, raw: dict, draft: bool | None, teams: list[str] | None) -> None:
        """Both are on the /pulls listing (``draft``, ``requested_teams``), so no extra call."""
        c = make_mock_connector()
        pr = _pr(number=5)
        pr._rawData.update(raw)

        ru = await PullRequestsSync(c).process_pull_request(make_repo(repo_id=10), pr)

        assert ru is not None
        assert (ru.record.is_draft, ru.record.requested_teams) == (draft, teams)
        stored = ru.record.to_arango_record()
        assert (stored["isDraft"], stored["requestedTeams"]) == (draft, teams)
        c.runtime.ds_call.assert_not_awaited()

    async def test_maps_fields_for_open_pr(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        sync = PullRequestsSync(c)
        ru = await sync.process_pull_request(repo, _pr(number=5))

        assert ru is not None
        assert isinstance(ru.record, PullRequestRecord)
        assert ru.record.external_record_id == "10/pull/5"
        assert ru.record.external_record_group_id == "10-pull-requests"
        assert ru.record.status == "OPEN"
        assert ru.record.labels == ["enhancement"]
        assert ru.record.assignee == ["bob"]
        assert ru.record.last_commit_sha == "sha-head"
        # Both live only on the single-PR payload; a listing entry leaves them
        # empty rather than paying a GET per PR to fill them in.
        assert ru.record.mergeable is None
        assert ru.record.merged_by is None

    async def test_pr_status_is_normalised_like_tickets(self) -> None:
        """Tickets store Status enum values; PRs must use the same convention or
        status filtering sees two vocabularies from one connector. Merged->DONE
        vs closed-unmerged->CANCELLED keeps the old 'merged' distinction."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        sync = PullRequestsSync(c)

        merged = await sync.process_pull_request(
            repo, _pr(number=5, state="closed", merged=True))
        abandoned = await sync.process_pull_request(
            repo, _pr(number=6, state="closed", merged=False))

        # merged_at, not `.merged` — the latter is unset on a listing entry
        # and reading it would fire a per-PR fetch.
        assert merged.record.status == "DONE"
        assert abandoned.record.status == "CANCELLED"

    @pytest.mark.parametrize(("state", "merged", "draft", "category"), [
        ("open", False, False, StateCategory.OPEN),
        ("open", False, True, StateCategory.OPEN),
        ("closed", True, False, StateCategory.DONE),
        ("closed", False, False, StateCategory.CANCELLED),
    ])
    async def test_the_state_category_is_set_from_the_merge_and_state(
        self, state: str, merged: bool, draft: bool, category: StateCategory,
    ) -> None:
        pr = _pr(number=5, state=state, merged=merged)
        pr.draft = draft
        ru = await PullRequestsSync(make_mock_connector()).process_pull_request(make_repo(repo_id=10), pr)
        assert ru.record.state_category == category
        assert ru.record.to_arango_record()["stateCategory"] == category.value

    async def test_merge_and_close_dates_come_from_the_listing(self) -> None:
        """Asked when a PR merged, the model had only "Merged". Both dates are on
        the listing payload, so they cost no extra call."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        sync = PullRequestsSync(c)
        day = int(datetime(2024, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)

        merged = await sync.process_pull_request(repo, _pr(number=5, state="closed", merged=True))
        abandoned = await sync.process_pull_request(repo, _pr(number=6, state="closed"))
        still_open = await sync.process_pull_request(repo, _pr(number=7))

        assert (merged.record.merged_at, merged.record.closed_at) == (day, day)
        assert (abandoned.record.merged_at, abandoned.record.closed_at) == (None, day)
        assert (still_open.record.merged_at, still_open.record.closed_at) == (None, None)
        assert merged.record.status_summary() == "Merged 2024-01-02"

    async def test_full_payload_still_yields_merge_state(self) -> None:
        """The reindex path fetches the whole PR, so raw_data carries the
        fields the listing omits and they must survive the same mapper."""
        c = make_mock_connector()
        repo = make_repo(repo_id=10)

        sync = PullRequestsSync(c)
        ru = await sync.process_pull_request(
            repo, _pr(number=5, state="closed", merged=True, mergeable=True, full_payload=True))

        assert ru.record.mergeable == "True"
        assert ru.record.merged_by == "maintainer"

    async def test_indexing_disabled_sets_auto_index_off(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        c.indexing_filters = SimpleNamespace(is_enabled=lambda _key: False)

        sync = PullRequestsSync(c)
        ru = await sync.process_pull_request(repo, _pr(number=5))

        assert ru is not None
        assert ru.record.indexing_status == "AUTO_INDEX_OFF"


class TestReindexCheck:
    async def test_unchanged_revision_returns_none(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        pr = _pr(number=5)
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(repo),
            "get_pull": ok_response(pr),
        })
        sync = PullRequestsSync(c)
        unchanged_rev = str(epoch_ms_or_now(pr.updated_at))
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5", external_record_group_id="10-pull-requests",
            external_revision_id=unchanged_rev,
        )

        result = await sync.check_and_fetch_updated_pr_for_reindex(record)
        assert result is None

    async def test_changed_revision_maps_full_pull(self) -> None:
        c = make_mock_connector()
        repo = make_repo(repo_id=10)
        pr = _pr(number=5, title="New title")
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(repo),
            "get_pull": ok_response(pr),
        })
        sync = PullRequestsSync(c)
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5", external_record_group_id="10-pull-requests",
            external_revision_id="stale-rev",
        )

        result = await sync.check_and_fetch_updated_pr_for_reindex(record)
        assert result is not None
        fresh_record, _perms = result
        assert fresh_record.record_name == "New title"

    async def test_missing_group_id_returns_none(self) -> None:
        c = make_mock_connector()
        sync = PullRequestsSync(c)
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5",
        )
        result = await sync.check_and_fetch_updated_pr_for_reindex(record)
        assert result is None

    async def test_malformed_ids_return_none(self) -> None:
        c = make_mock_connector()
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="not-int", external_record_group_id="abc-pull-requests",
        )
        assert await PullRequestsSync(c).check_and_fetch_updated_pr_for_reindex(record) is None

    async def test_repo_lookup_failure_returns_none(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {"get_repo_by_id": failed_response("404")})
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5", external_record_group_id="10-pull-requests",
        )
        assert await PullRequestsSync(c).check_and_fetch_updated_pr_for_reindex(record) is None

    async def test_pr_lookup_failure_returns_none(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(make_repo(repo_id=10)),
            "get_pull": failed_response("404"),
        })
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5", external_record_group_id="10-pull-requests",
        )
        assert await PullRequestsSync(c).check_and_fetch_updated_pr_for_reindex(record) is None


class TestPrMappingAndFetchEdges:
    def test_is_after_treats_naive_and_missing_as_fresh(self) -> None:
        sync = PullRequestsSync(make_mock_connector())
        since = datetime(2024, 1, 1, tzinfo=timezone.utc)
        assert sync._is_after(SimpleNamespace(updated_at=None), since) is True
        naive = datetime(2024, 6, 1)
        assert sync._is_after(SimpleNamespace(updated_at=naive), since) is True
        assert sync._is_after(SimpleNamespace(updated_at=datetime(2020, 1, 1)), since) is False

    async def test_process_exception_returns_none(self) -> None:
        c = make_mock_connector()

        class _BadPR:
            number = 1
            labels: list = []
            assignees: list = []
            requested_reviewers: list = []
            user = None
            head = None
            updated_at = None
            created_at = None
            html_url = "https://github.com/acme/widgets/pull/1"
            _rawData: dict = {}

            @property
            def title(self) -> str:
                raise RuntimeError("bad")

        assert await PullRequestsSync(c).process_pull_request(make_repo(repo_id=10), _BadPR()) is None

    async def test_attachments_follow_indexing_flag(self) -> None:
        """The PR is stamped in process_pull_request; the attachment is stamped
        inside the real comments helper (single construction point, so the
        stream-time comment-attachment path is covered too)."""
        from app.connectors.sources.github_teams.comments import CommentsHelper

        c = make_mock_connector()
        c.indexing_filters = SimpleNamespace(is_enabled=lambda _key: False)
        c.pull_requests._prs_indexing_enabled = lambda: False
        c.comments = CommentsHelper(c)
        c.comments.clean_github_content = AsyncMock(return_value=("", [
            {"type": "pdf", "href": "https://github.com/user-attachments/files/1/x.pdf"},
        ]))

        updates = await PullRequestsSync(c)._build_pr_records(make_repo(repo_id=10), [_pr(number=1)])

        assert updates[0].record.indexing_status == "AUTO_INDEX_OFF"
        attachment_updates = updates[1:]
        assert attachment_updates
        assert all(u.record.indexing_status == "AUTO_INDEX_OFF" for u in attachment_updates)

    async def test_build_blocks_requires_group_id(self) -> None:
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5",
        )
        with pytest.raises(HTTPException) as exc:
            await PullRequestsSync(make_mock_connector()).build_pull_request_blocks(record)
        assert exc.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_build_blocks_repo_failure_raises(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": failed_response(
                "rate limited", status_code=HttpStatusCode.TOO_MANY_REQUESTS.value
            ),
        })
        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="x", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5", external_record_group_id="10-pull-requests",
        )
        with pytest.raises(HTTPException) as exc:
            await PullRequestsSync(c).build_pull_request_blocks(record)
        assert exc.value.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value


class TestBuildPullRequestBlocks:
    async def test_commits_and_comments_have_distinct_block_group_indices(self) -> None:
        """Regression test: when a PR has both a commits section and conversation
        comments, the commits BlockGroup and the first comment BlockGroup must not
        share an index — they previously both landed on index=1 because the comment
        numbering started at parent_index + 1 (0 + 1) without accounting for the
        commits group already occupying index 1."""
        c = make_mock_connector()
        c.comments = CommentsHelper(c)
        repo = make_repo(repo_id=10)
        pr = _pr(number=5)

        c.runtime.ds_call.side_effect = _dispatch(c, {
            "get_repo_by_id": ok_response(repo),
            "get_pull": ok_response(pr),
            "get_pull_commits": ok_response([
                SimpleNamespace(
                    commit=SimpleNamespace(message="fix bug", committer=SimpleNamespace(date=None)),
                    html_url="https://github.com/acme/widgets/commit/abc", sha="abc",
                ),
            ]),
            "list_issue_comments": ok_response([
                SimpleNamespace(
                    body="looks good", user=SimpleNamespace(login="reviewer"),
                    html_url="https://github.com/acme/widgets/pull/5#issuecomment-1",
                    updated_at=None, id=1,
                ),
            ]),
            "get_pull_reviews": ok_response([]),
            "get_pull_review_comments": ok_response([]),
            "get_pull_file_changes": ok_response([]),
        })

        record = PullRequestRecord(
            id="r1", org_id="org-1", record_name="PR #5", record_type="PULL_REQUEST",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="10/pull/5", external_record_group_id="10-pull-requests",
            weburl="https://github.com/acme/widgets/pull/5",
        )

        sync = PullRequestsSync(c)
        blocks_json = await sync.build_pull_request_blocks(record)
        container = BlocksContainer.model_validate_json(blocks_json)

        indices = [bg.index for bg in container.block_groups]
        assert len(indices) == len(set(indices)), f"duplicate block group indices: {indices}"

        commits_bg = next(bg for bg in container.block_groups if bg.name == "Commits")
        comment_bg = next(bg for bg in container.block_groups if bg.name and bg.name.startswith("Comment by"))
        assert commits_bg.index != comment_bg.index
        # Comments remain declared children of bg_0 (the description), not of
        # the commits group, even though the commits group was numbered first.
        assert comment_bg.parent_index == 0


def _dispatch(c: object, mapping: dict[str, object]) -> object:
    by_identity = {getattr(c.data_source, name): response for name, response in mapping.items()}

    def _fn(method: object, *args: object, **kwargs: object) -> object:
        if method in by_identity:
            return by_identity[method]
        raise AssertionError(f"unmocked ds_call for {method!r}")

    return _fn


_T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


class _FakeGitHub:
    """`/pulls`, `/issues` and `/pulls/{n}` over a set of pull requests, the way GitHub orders them.

    A comment moves ``updated_at`` but not the position in the ``/pulls`` order (``key``): live, 8 of 8
    out-of-order pull requests were commented ones (deep audit D5-2). ``/issues`` is filtered and
    ordered by ``updated_at`` and lists pull requests as stubs, next to plain issues.
    """

    def __init__(self, count: int, *, issues: int = 0) -> None:
        self.clock = 1000
        self.prs: dict[int, dict] = {}
        for n in range(1, count + 1):
            self.clock += 10
            self.prs[n] = {"updated": self.clock, "key": self.clock}
        self.issue_updates = {10_000 + i: 1000 + i for i in range(issues)}
        self.calls: list[str] = []
        self.on_get_pull = None  # hook(number) run before get_pull answers

    def comment(self, number: int) -> None:
        self.clock += 10
        self.prs[number]["updated"] = self.clock  # position unchanged

    def change(self, number: int) -> None:
        self.clock += 10
        self.prs[number]["updated"] = self.prs[number]["key"] = self.clock

    def _pr(self, number: int) -> SimpleNamespace:
        pr = _pr(number=number)
        pr.updated_at = _T0 + timedelta(seconds=self.prs[number]["updated"])
        return pr

    def dispatch(self, c: object):  # noqa: ANN202
        async def ds_call(fn, *args, **kw):  # noqa: ANN202
            name = fn._mock_name or "?"
            if fn is c.data_source.list_pulls:
                self.calls.append("list_pulls")
                rows = sorted(self.prs, key=lambda n: -self.prs[n]["key"])
                page = kw["page"]
                return ok_response([self._pr(n) for n in rows[(page - 1) * 100:page * 100]])
            if fn is c.data_source.list_issues:
                self.calls.append("list_issues")
                since = kw["since"]
                items = [(n, v["updated"], True) for n, v in self.prs.items()]
                items += [(n, u, False) for n, u in self.issue_updates.items()]
                items = sorted((i for i in items if _T0 + timedelta(seconds=i[1]) >= since), key=lambda i: -i[1])
                out = []
                for number, updated, is_pr in items:
                    kind = "pull" if is_pr else "issues"
                    out.append(SimpleNamespace(
                        number=number, updated_at=_T0 + timedelta(seconds=updated),
                        html_url=f"https://github.com/acme/widgets/{kind}/{number}",
                    ))
                return ok_response(out[(kw["page"] - 1) * 100:kw["page"] * 100])
            if fn is c.data_source.get_pull:
                self.calls.append("get_pull")
                if self.on_get_pull:
                    self.on_get_pull(args[2])
                return ok_response(self._pr(args[2]))
            raise AssertionError(f"unexpected call {name}")
        return ds_call


class TestCommentOnlyChanges:
    """A new comment moves a pull request's ``updated_at`` but not its place in ``/pulls``, so the early
    stop at the checkpoint skips it and the checkpoint then passes it (deep audit D5-2)."""

    def _setup(self, gh: _FakeGitHub):  # noqa: ANN202
        c = make_mock_connector()
        state = {"checkpoint": None, "stored": {}}
        c.runtime.ds_call = AsyncMock(side_effect=gh.dispatch(c))

        async def process(updates, _marks) -> bool:
            for ru in updates:
                state["stored"][ru.record.external_record_id] = ru.record.external_revision_id
            return True

        async def stored(_connector_id, ids):  # noqa: ANN202
            return {i: SimpleNamespace(external_revision_id=state["stored"][i]) for i in ids if i in state["stored"]}

        c.issues.process_new_records = AsyncMock(side_effect=process)
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(side_effect=stored)
        c.issues._get_sync_checkpoint = AsyncMock(side_effect=lambda _g: state["checkpoint"])
        c.issues._update_sync_checkpoint = AsyncMock(side_effect=lambda _g, ms: state.update(checkpoint=ms))
        c.issues._read_checkpoint = AsyncMock(return_value={})
        c.issues._write_checkpoint = AsyncMock()
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        return c, PullRequestsSync(c), state

    @staticmethod
    def _truth(gh: _FakeGitHub) -> dict[str, str]:
        return {
            f"10/pull/{n}": str(int((_T0 + timedelta(seconds=v["updated"])).timestamp() * 1000))
            for n, v in gh.prs.items()
        }

    async def test_a_comment_beyond_the_stop_page_is_read_again(self) -> None:
        gh = _FakeGitHub(250)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        assert await sync.fetch_prs_batched(repo) is True
        gh.comment(5)  # sits on page 3 of /pulls, far past the stop
        gh.calls.clear()

        assert await sync.fetch_prs_batched(repo) is True

        assert state["stored"] == self._truth(gh)
        assert gh.calls.count("get_pull") == 1
        assert state["checkpoint"] == int((_T0 + timedelta(seconds=gh.prs[5]["updated"])).timestamp() * 1000)

    async def test_the_reread_stores_no_pull_request_before_the_window_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The re-read lists from a second before the start; a sub-second window start leaves a pull
        request updated in that second outside the window, and the ``/pulls`` walk skips it too."""
        gh = _FakeGitHub(5)  # pull request 1 updated at _T0 + 1010 s
        c, sync, state = self._setup(gh)
        window = _T0 + timedelta(seconds=1010.5)
        monkeypatch.setattr("app.connectors.sources.github_teams.pull_requests.sync_window_start", lambda _f: window)

        assert await sync.fetch_prs_batched(make_repo(repo_id=10)) is True

        assert "10/pull/1" not in state["stored"]
        assert set(state["stored"]) == {f"10/pull/{n}" for n in range(2, 6)}

    async def test_a_quiet_run_costs_one_extra_call_and_no_get_pull(self) -> None:
        gh = _FakeGitHub(250, issues=3)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        await sync.fetch_prs_batched(repo)
        gh.calls.clear()

        await sync.fetch_prs_batched(repo)

        assert gh.calls == ["list_pulls", "list_issues"]

    async def test_a_change_the_walk_read_is_not_fetched_again(self) -> None:
        gh = _FakeGitHub(250)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        await sync.fetch_prs_batched(repo)
        gh.change(250)
        gh.calls.clear()

        await sync.fetch_prs_batched(repo)

        assert "get_pull" not in gh.calls
        assert state["stored"] == self._truth(gh)

    async def test_a_busy_run_costs_one_listing_page_per_hundred_changes_and_one_get_pull_per_missed_pr(self) -> None:
        gh = _FakeGitHub(900)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        await sync.fetch_prs_batched(repo)
        for n in range(1, 301):  # 300 pull requests changed, the walk reads them
            gh.change(n)
        for n in (401, 402, 403):  # and 3 only commented, far past the stop
            gh.comment(n)
        gh.calls.clear()

        await sync.fetch_prs_batched(repo)

        assert (gh.calls.count("list_pulls"), gh.calls.count("list_issues"), gh.calls.count("get_pull")) == (4, 4, 3)
        assert state["stored"] == self._truth(gh)

    async def test_the_first_sync_and_a_repo_without_issues_do_not_list_issues(self) -> None:
        gh = _FakeGitHub(120)
        c, sync, state = self._setup(gh)
        await sync.fetch_prs_batched(make_repo(repo_id=10))
        assert "list_issues" not in gh.calls
        gh.comment(3)
        repo = make_repo(repo_id=10)
        repo.has_issues = False
        gh.calls.clear()
        await sync.fetch_prs_batched(repo)
        assert "list_issues" not in gh.calls

    async def test_a_failed_listing_or_get_pull_keeps_the_checkpoint(self) -> None:
        gh = _FakeGitHub(250)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        await sync.fetch_prs_batched(repo)
        before = state["checkpoint"]
        gh.comment(5)
        real = c.runtime.ds_call.side_effect

        async def failing(fn, *a, **kw):  # noqa: ANN202
            if fn is c.data_source.get_pull:
                return failed_response("boom", status_code=502)
            return await real(fn, *a, **kw)

        c.runtime.ds_call.side_effect = failing
        assert await sync.fetch_prs_batched(repo) is False
        assert state["checkpoint"] == before

        async def failing_listing(fn, *a, **kw):  # noqa: ANN202
            if fn is c.data_source.list_issues:
                return failed_response("boom", status_code=502)
            return await real(fn, *a, **kw)

        c.runtime.ds_call.side_effect = failing_listing
        assert await sync.fetch_prs_batched(repo) is False
        assert state["checkpoint"] == before

        c.runtime.ds_call.side_effect = real  # the next sync still finds it
        assert await sync.fetch_prs_batched(repo) is True
        assert state["stored"] == self._truth(gh)

    async def test_a_failure_line_carries_no_response_text(self) -> None:
        gh = _FakeGitHub(250)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        await sync.fetch_prs_batched(repo)
        gh.comment(5)
        real = c.runtime.ds_call.side_effect
        secret = "SECRET-BODY-TEXT"

        async def failing(fn, *a, **kw):  # noqa: ANN202
            if fn in (c.data_source.get_pull, c.data_source.list_issues):
                return failed_response(f"GitHub said: {secret}", status_code=502)
            return await real(fn, *a, **kw)

        c.runtime.ds_call.side_effect = failing
        assert await sync.fetch_prs_batched(repo) is False
        assert_not_logged_mock(sync.logger, secret)

    async def test_a_pull_request_that_maps_to_no_record_keeps_the_checkpoint(self) -> None:
        """A mapping error yields no record and an empty batch is stored fine: the checkpoint must
        still not pass the commented pull request, or its change is never stored."""
        gh = _FakeGitHub(250)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        await sync.fetch_prs_batched(repo)
        before = state["checkpoint"]
        gh.comment(5)
        real_build = sync._build_pr_records
        sync._build_pr_records = AsyncMock(return_value=[])

        assert await sync.fetch_prs_batched(repo) is False
        assert state["checkpoint"] == before

        sync._build_pr_records = real_build  # the next sync still finds it
        assert await sync.fetch_prs_batched(repo) is True
        assert state["stored"] == self._truth(gh)

    @pytest.mark.parametrize("seed", [11, 4242, 20261206, 7, 90210])
    async def test_no_pull_request_is_skipped_across_three_runs_of_random_activity(self, seed: int) -> None:
        import random

        rng = random.Random(seed)
        gh = _FakeGitHub(rng.randint(150, 350), issues=rng.randint(0, 5))
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        assert await sync.fetch_prs_batched(repo) is True
        for run in range(3):
            for _ in range(rng.randint(1, 12)):
                number = rng.randint(1, len(gh.prs))
                (gh.comment if rng.random() < 0.7 else gh.change)(number)
            assert await sync.fetch_prs_batched(repo) is True
            assert state["stored"] == self._truth(gh), f"seed {seed} run {run}"

    async def test_a_change_between_the_listing_and_get_pull_is_not_passed_by_the_checkpoint(self) -> None:
        """PR 5 needs a re-read. While it is fetched, PR 7 gets a comment and PR 5 changes again: get_pull's
        newer updated_at must not become the checkpoint, or PR 7's comment is lost."""
        gh = _FakeGitHub(250)
        c, sync, state = self._setup(gh)
        repo = make_repo(repo_id=10)
        assert await sync.fetch_prs_batched(repo) is True
        gh.comment(5)
        fired = []

        def race(number: int) -> None:
            if number == 5 and not fired:
                fired.append(1)
                gh.comment(7)
                gh.comment(5)
        gh.on_get_pull = race
        assert await sync.fetch_prs_batched(repo) is True
        gh.on_get_pull = None
        assert await sync.fetch_prs_batched(repo) is True
        assert state["stored"] == self._truth(gh)
