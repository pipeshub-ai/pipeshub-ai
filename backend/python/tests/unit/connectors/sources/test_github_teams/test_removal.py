"""Removal of what left GitHub or the sync's scope: RecordRemover, RepoScopeReconciler,
IssueReconciler, and the connector/projects code that decides when they may act."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
import pytest

from app.connectors.core.base.connector.failure_notices import SyncRunState
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.github.connector import GithubConnector
from app.connectors.sources.github_teams.comments import (
    CommentsHelper,
    attachment_key,
    attachment_url,
)
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.github_teams.issue_reconciler import IssueReconciler
from app.connectors.sources.github_teams.issues import IssuesSync
from app.connectors.sources.github_teams.projects import ProjectsSync
from app.connectors.sources.github_teams.pull_requests import PullRequestsSync
from app.connectors.sources.github_teams.record_removal import RecordRemover
from app.connectors.sources.github_teams.repo_scope import (
    MISSING_REPO_GRACE_MS,
    REPO_MISSING,
    RepoScopeReconciler,
)
from app.connectors.sources.github_teams.runtime import RuntimeHelper
from app.models.entities import RecordType
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.sources.client.github.github import GitHubResponse
from app.sources.external.github.github_async import GitHubAsyncDataSource
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_mock_connector,
    make_repo,
    ok_response,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _record(rid: str, external_id: str, record_type: str = RecordType.TICKET.value,
            updated_ms: int = 0, *, name: str | None = None, placeholder: bool = False,
            connector_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=rid, external_record_id=external_id, record_type=record_type,
                           source_updated_at=updated_ms, record_name=name or external_id,
                           is_placeholder=placeholder, connector_id=connector_id)


def _processor() -> MagicMock:
    p = MagicMock()
    p.get_records_by_parent = AsyncMock(return_value=[])
    p.on_records_detached_from_parent = AsyncMock()
    p.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    p.on_record_group_deleted = AsyncMock(return_value=True)
    p.get_records_in_record_group = AsyncMock(return_value=[])
    p.get_nodes_by_filters = AsyncMock(return_value=[])
    p.full_sync_running = MagicMock(return_value=False)
    p.get_record_group_by_external_id = AsyncMock(return_value=SimpleNamespace(id="g"))
    p.on_new_record_groups = AsyncMock()
    p.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    return p


# --------------------------------------------------------------------- RecordRemover


class TestRecordRemover:
    async def test_sub_issues_survive_and_lose_their_parent(self) -> None:
        p = _processor()
        p.get_records_by_parent = AsyncMock(return_value=[
            _record("child", "1/issues/2"), _record("file", "https://x#1/issues/1", RecordType.FILE.value)])
        await RecordRemover(p, "conn", MagicMock()).remove_records([_record("parent", "1/issues/1")])
        p.on_records_detached_from_parent.assert_awaited_once_with(["child"])
        args, kwargs = p.on_records_deleted_cascade.call_args
        assert args[0] == ["parent"] and kwargs["cascade_children"] is False

    async def test_a_pull_requests_files_go_with_it_but_its_other_children_do_not(self) -> None:
        p = _processor()
        p.get_records_by_parent = AsyncMock(return_value=[
            _record("file", "https://x#1/pull/1", RecordType.FILE.value),
            _record("other", "1/pull/9", RecordType.PULL_REQUEST.value)])
        pr = _record("pr", "1/pull/1", RecordType.PULL_REQUEST.value)
        await RecordRemover(p, "conn", MagicMock()).remove_records([pr])
        assert p.on_records_deleted_cascade.call_args.args[0] == ["pr", "file"]

    async def test_a_pull_requests_files_in_the_trash_go_with_it(self) -> None:
        p = _processor()
        trashed = _record("trashed-file", "https://x#1/pull/1", RecordType.FILE.value)

        async def children(conn: str, parent: str, *a: object, visibility: RecordVisibility = RecordVisibility.LIVE,
                           **k: object) -> list:
            return [trashed] if visibility == RecordVisibility.ALL else []

        p.get_records_by_parent = AsyncMock(side_effect=children)
        await RecordRemover(p, "conn", MagicMock()).remove_records(
            [_record("pr", "1/pull/1", RecordType.PULL_REQUEST.value)])
        assert p.on_records_deleted_cascade.call_args.args[0] == ["pr", "trashed-file"]

    async def test_a_refused_delete_raises(self) -> None:
        p = _processor()
        p.on_records_deleted_cascade = AsyncMock(return_value={"success": False, "reason": "locked"})
        with pytest.raises(RuntimeError):
            await RecordRemover(p, "conn", MagicMock()).remove_records([_record("a", "1/issues/1")])

    async def test_group_removal_pages_until_empty_then_drops_the_group(self) -> None:
        p = _processor()
        p.get_records_in_record_group = AsyncMock(side_effect=[[_record("a", "x")], [_record("b", "y")], []])
        removed = await RecordRemover(p, "conn", MagicMock()).remove_group("1-work-items")
        assert removed == 2
        p.on_record_group_deleted.assert_awaited_once_with("1-work-items", "conn")

    async def test_group_removal_stops_when_deletes_do_not_take_effect(self) -> None:
        p = _processor()
        p.get_records_in_record_group = AsyncMock(return_value=[_record("a", "x")])
        with pytest.raises(RuntimeError):
            await RecordRemover(p, "conn", MagicMock()).remove_group("1-work-items")


# --------------------------------------------------------------------- RepoScopeReconciler


class TestRepoScopeReconciler:
    def _subject(self, groups: list[dict]) -> tuple[RepoScopeReconciler, MagicMock, MagicMock, MagicMock]:
        p = _processor()
        p.get_nodes_by_filters = AsyncMock(return_value=groups)
        remover = MagicMock()
        remover.remove_group = AsyncMock(return_value=0)
        sync_point = MagicMock()
        sync_point.delete_sync_point = AsyncMock()
        sync_point.read_sync_point = AsyncMock(return_value={})
        sync_point.update_sync_point = AsyncMock()
        return RepoScopeReconciler(p, remover, sync_point, "conn", MagicMock()), p, remover, sync_point

    async def test_out_of_scope_repo_is_removed_with_children_and_checkpoints(self) -> None:
        subject, p, remover, sync_point = self._subject([
            {"externalGroupId": "1"}, {"externalGroupId": "1-work-items"}, {"externalGroupId": "2"},
            {"externalGroupId": "org-9"}, {"externalGroupId": "org-8"}])
        assert await subject.remove_out_of_scope({2}) is True
        removed = [c.args[0] for c in remover.remove_group.await_args_list]
        assert removed == ["1-work-items", "1-pull-requests", "1-code-repository", "1"]
        assert sync_point.delete_sync_point.await_count == 3
        p.on_record_group_deleted.assert_not_awaited()  # org groups go only after the repos synced
        await subject.remove_empty_orgs({9})
        p.on_record_group_deleted.assert_awaited_once_with("org-8", "conn")

    async def test_a_removed_repository_drops_its_local_git_copy_and_a_kept_one_does_not(self) -> None:
        subject, _, _, _ = self._subject([{"externalGroupId": "1"}, {"externalGroupId": "2"}])
        subject.on_repo_removed = AsyncMock()
        assert await subject.remove_out_of_scope({2}) is True
        subject.on_repo_removed.assert_awaited_once_with("1")

    async def test_a_repository_still_served_is_kept_with_its_org_group(self) -> None:
        subject, p, remover, _ = self._subject([{"externalGroupId": "1"}, {"externalGroupId": "org-8"}])
        assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=True)) is False
        remover.remove_group.assert_not_awaited()
        p.on_record_group_deleted.assert_not_awaited()

    # ---- a 404 hides the repository first; only the grace period deletes it

    async def test_a_404_hides_the_repository_and_keeps_its_records(self) -> None:
        subject, p, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        notes: list[str] = []
        assert await subject.remove_out_of_scope(
            set(), AsyncMock(return_value=REPO_MISSING), notes.append) is False
        remover.remove_group.assert_not_awaited()
        sync_point.delete_sync_point.assert_not_awaited()
        (group, grants), = p.on_new_record_groups.await_args.args[0]
        assert group.id == "g" and grants == []  # nobody may read it
        saved = sync_point.update_sync_point.await_args.args[1]
        assert saved["keepOnFullSync"] is True and list(json.loads(saved["repos"])) == ["1"]
        assert len(notes) == 1 and "acme/widgets" in notes[0] and "answers 404" in notes[0]

    async def test_many_hidden_repositories_make_one_notice_and_one_marker_write(self) -> None:
        names = [f"acme/r{i}" for i in range(12)]
        subject, _, _, sync_point = self._subject(
            [{"externalGroupId": str(i + 1), "groupName": n} for i, n in enumerate(names)])
        notes: list[str] = []
        await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING), notes.append)
        assert len(notes) == 1 and "acme/r0" in notes[0] and "and others" in notes[0], notes
        assert "hid them" in notes[0] and "delete their records on" in notes[0]
        assert sync_point.update_sync_point.await_count == 1
        assert len(json.loads(sync_point.update_sync_point.await_args.args[1]["repos"])) == 12

    async def test_marker_is_saved_once_when_repositories_come_back_and_are_removed(self) -> None:
        subject, _, _, sync_point = self._subject(
            [{"externalGroupId": str(i), "groupName": f"acme/r{i}"} for i in (1, 2, 3, 4)])
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": 5, "2": 5, "3": 5})})
        # 1 and 2 are back, 3 left the filter, 4 is newly missing
        answers = {3: False, 4: REPO_MISSING}
        await subject.remove_out_of_scope({1, 2}, AsyncMock(side_effect=lambda i, n: answers[i]), lambda _: None)
        assert sync_point.update_sync_point.await_count == 1
        assert list(json.loads(sync_point.update_sync_point.await_args.args[1]["repos"])) == ["4"]

    async def test_it_is_deleted_once_the_grace_period_has_passed(self) -> None:
        subject, p, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        long_ago = get_epoch_timestamp_in_ms() - MISSING_REPO_GRACE_MS - 1
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": long_ago})})
        assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING)) is True
        assert [c.args[0] for c in remover.remove_group.await_args_list][-1] == "1"
        p.on_new_record_groups.assert_not_awaited()  # already hidden
        sync_point.delete_sync_point.assert_any_await(ANY)  # the marker, after its checkpoints

    async def test_it_stays_hidden_inside_the_grace_period_and_its_grants_are_withdrawn_again(self) -> None:
        """A sync that ran while the marker could not be read may have restored the grants."""
        subject, p, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        since = get_epoch_timestamp_in_ms()
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": since})})
        notes: list[str] = []
        assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING), notes.append) is False
        remover.remove_group.assert_not_awaited()
        (_, grants), = p.on_new_record_groups.await_args.args[0]
        assert grants == []
        sync_point.update_sync_point.assert_not_awaited()  # its grace period keeps its start
        assert len(notes) == 1

    async def test_a_repository_that_answers_on_the_recheck_ends_its_missing_interval(self) -> None:
        """The org listing omitted it but GitHub answers for it by id: a later 404 starts a new grace period."""
        subject, _, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": 5})})
        assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=True)) is False
        remover.remove_group.assert_not_awaited()
        sync_point.delete_sync_point.assert_awaited_once()  # the marker, now empty

    async def test_the_notice_gives_each_repository_its_own_deletion_date(self) -> None:
        subject, _, _, sync_point = self._subject(
            [{"externalGroupId": "1", "groupName": "acme/a"}, {"externalGroupId": "2", "groupName": "acme/b"}])
        day = 24 * 3600 * 1000
        now = get_epoch_timestamp_in_ms()
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": now - 3 * day})})
        notes: list[str] = []
        await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING), notes.append)

        def date(ms: int) -> str:
            return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

        a_on, b_on = date(now - 3 * day + MISSING_REPO_GRACE_MS), date(now + MISSING_REPO_GRACE_MS)
        assert f"{a_on} (acme/a)" in notes[0] and f"{b_on} (acme/b)" in notes[0], notes

    async def test_a_repository_that_answers_again_loses_its_marker(self) -> None:
        subject, _, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": 5})})
        assert await subject.remove_out_of_scope({1}, AsyncMock(return_value=REPO_MISSING)) is True
        remover.remove_group.assert_not_awaited()
        sync_point.delete_sync_point.assert_awaited_once()  # the marker alone

    async def test_taking_a_hidden_repository_out_of_the_filter_removes_it_at_once(self) -> None:
        subject, _, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": get_epoch_timestamp_in_ms()})})
        assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=False)) is True
        assert [c.args[0] for c in remover.remove_group.await_args_list][-1] == "1"

    async def test_an_unreadable_marker_still_withdraws_access_but_deletes_nothing_missing(self) -> None:
        """1 answers 404, 2 left the filter: 1 loses its grants and keeps its records, 2 goes; the marker,
        whose stored value is unknown, is not written."""
        subject, p, remover, sync_point = self._subject([
            {"externalGroupId": "1", "groupName": "acme/gone"}, {"externalGroupId": "2", "groupName": "acme/old"}])
        sync_point.read_sync_point = AsyncMock(side_effect=RuntimeError("store down"))
        answers = {1: REPO_MISSING, 2: False}
        notes: list[str] = []
        assert await subject.remove_out_of_scope(
            set(), AsyncMock(side_effect=lambda i, n: answers[i]), notes.append) is False
        (group, grants), = p.on_new_record_groups.await_args.args[0]
        assert group.id == "g" and grants == []
        assert [c.args[0] for c in remover.remove_group.await_args_list] == [
            "2-work-items", "2-pull-requests", "2-code-repository", "2"]
        sync_point.update_sync_point.assert_not_awaited()
        assert len(notes) == 1 and "acme/gone" in notes[0]
        assert "a date not known yet" in notes[0] and "20" not in notes[0], notes  # no guessed date

    async def test_an_app_level_connector_removes_a_missing_repository_at_once(self) -> None:
        """Every record of an app-level connector is readable regardless of grants: hiding would hide nothing."""
        subject, p, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "me/notes"}])
        subject.hides_by_grants = False
        notes: list[str] = []
        assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING), notes.append) is True
        assert [c.args[0] for c in remover.remove_group.await_args_list][-1] == "1"
        p.on_new_record_groups.assert_not_awaited()
        sync_point.update_sync_point.assert_not_awaited()
        assert notes == []

    async def test_a_full_sync_keeps_the_records_of_a_repository_github_still_answers_for(self) -> None:
        """The listing dropped it but GitHub answers (or cannot say): it is kept, so a full sync must not unlink it."""
        subject, p, remover, _ = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        p.full_sync_running = MagicMock(return_value=True)
        p.note_kept_record_group = AsyncMock()
        p.note_kept_records = MagicMock()
        for answer in (True, None):
            p.note_kept_record_group.reset_mock()
            assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=answer)) is False
            assert p.note_kept_record_group.await_count == 4, answer
        remover.remove_group.assert_not_awaited()

    async def test_the_notice_names_no_more_repositories_than_its_heading(self) -> None:
        """12 hidden over two dates: the heading lists 10 and others; the dates must not list all 12."""
        groups = [{"externalGroupId": str(i + 1), "groupName": f"acme/r{i:02d}"} for i in range(12)]
        subject, _, _, sync_point = self._subject(groups)
        day = 24 * 3600 * 1000
        now = get_epoch_timestamp_in_ms()
        sync_point.read_sync_point = AsyncMock(
            return_value={"repos": json.dumps({str(i + 1): now - 3 * day for i in range(0, 12, 2)})})
        notes: list[str] = []
        await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING), notes.append)
        named = {f"acme/r{i:02d}" for i in range(12) if f"acme/r{i:02d}" in notes[0]}
        assert named == {f"acme/r{i:02d}" for i in range(10)}, notes
        assert "and others" in notes[0]

    async def test_an_unlicensed_connector_removes_a_missing_repository_at_once(self) -> None:
        """Unlicensed, the creator reads the whole connector and grants are not written: hiding would hide nothing."""
        subject, p, remover, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        p.skips_permission_writes = AsyncMock(return_value=True)
        notes: list[str] = []
        assert await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING), notes.append) is True
        assert [c.args[0] for c in remover.remove_group.await_args_list][-1] == "1"
        p.on_new_record_groups.assert_not_awaited()
        sync_point.update_sync_point.assert_not_awaited()
        assert notes == []

    async def test_a_full_sync_keeps_the_records_of_a_hidden_repository(self) -> None:
        subject, p, _, sync_point = self._subject([{"externalGroupId": "1", "groupName": "acme/widgets"}])
        sync_point.read_sync_point = AsyncMock(return_value={"repos": json.dumps({"1": get_epoch_timestamp_in_ms()})})
        p.full_sync_running = MagicMock(return_value=True)
        p.note_kept_record_group = AsyncMock()
        p.note_kept_records = MagicMock()
        p.get_records_in_record_group = AsyncMock(side_effect=lambda c, g, *a, **k: [_record("r-" + g, g)] if g == "1-work-items" else [])
        await subject.remove_out_of_scope(set(), AsyncMock(return_value=REPO_MISSING))
        assert p.note_kept_record_group.await_count == 4
        p.note_kept_records.assert_any_call("conn", ["r-1-work-items"], access_read=True)

    async def test_in_scope_and_trash_marked_groups_are_left_alone(self) -> None:
        subject, p, remover, _ = self._subject([
            {"externalGroupId": "2"}, {"externalGroupId": "3", "isDeletedAtSource": True}, {"externalGroupId": "org-9"}])
        await subject.remove_out_of_scope({2})
        await subject.remove_empty_orgs({9})
        remover.remove_group.assert_not_awaited()
        p.on_record_group_deleted.assert_not_awaited()


# --------------------------------------------------------------------- IssueReconciler


def _reconciler(responses: dict, stored: list) -> tuple[IssueReconciler, MagicMock, MagicMock]:
    ds = MagicMock()
    runtime = MagicMock()

    async def ds_call(method: object, *args: object, **kwargs: object) -> GitHubResponse:
        if method is ds.graphql_query:
            return responses["graphql"].pop(0)
        return responses["get_issue"][args[2]]

    runtime.ds_call = AsyncMock(side_effect=ds_call)
    p = _processor()
    p.get_records_in_record_group = AsyncMock(return_value=stored)
    remover = MagicMock()
    remover.remove_records = AsyncMock()
    return IssueReconciler(runtime, lambda: ds, p, remover, "conn", MagicMock()), remover, runtime


def _numbers_page(numbers: list[int], more: bool = False, updated: dict[int, str] | None = None) -> GitHubResponse:
    return GitHubResponse(success=True, data={"repository": {"issues": {
        "nodes": [{"number": n, "updatedAt": (updated or {}).get(n, "1970-01-01T00:00:00Z")} for n in numbers],
        "pageInfo": {"hasNextPage": more, "endCursor": "c"}}}})


def _issue_at(full_name: str, number: int) -> GitHubResponse:
    return GitHubResponse(success=True, data=SimpleNamespace(html_url=f"https://github.com/{full_name}/issues/{number}"))


class TestIssueReconciler:
    async def test_source_total(self) -> None:
        subject, _, _ = _reconciler({"graphql": [GitHubResponse(success=True, data={"repository": {"issues": {"totalCount": 7}}})]}, [])
        assert await subject.source_total("acme", "widgets") == 7

    async def test_deleted_and_transferred_issues_are_removed_existing_ones_kept(self) -> None:
        stored = [_record("r1", "1001/issues/1"), _record("r2", "1001/issues/2"), _record("r3", "1001/issues/3"),
                  _record("r4", "1001/issues/4")]
        subject, remover, _ = _reconciler({
            "graphql": [_numbers_page([1])],
            "get_issue": {
                2: GitHubResponse(success=False, status_code=410, error="gone"),
                3: _issue_at("acme/elsewhere", 9),  # 301 followed to the new home
                4: _issue_at("acme/widgets", 4),  # GraphQL lagging; REST says it is here
            }}, stored)
        total = await subject.reconcile(make_repo(), "1001-work-items", AsyncMock(return_value=True))
        assert total == (1, 1)
        removed = [r.id for r in remover.remove_records.call_args.args[0]]
        assert removed == ["r2", "r3"]

    async def test_an_unclear_answer_removes_nothing(self) -> None:
        stored = [_record("r1", "1001/issues/1"), _record("r2", "1001/issues/2")]
        subject, remover, _ = _reconciler({
            "graphql": [_numbers_page([1])],
            "get_issue": {2: GitHubResponse(success=False, status_code=502, error="bad gateway")}}, stored)
        assert await subject.reconcile(make_repo(), "1001-work-items", AsyncMock(return_value=True)) is None
        remover.remove_records.assert_not_awaited()

    async def test_a_failed_sweep_page_removes_nothing(self) -> None:
        subject, remover, _ = _reconciler({
            "graphql": [_numbers_page([1], more=True), GitHubResponse(success=False, status_code=502, error="x")]},
            [_record("r2", "1001/issues/2")])
        assert await subject.reconcile(make_repo(), "1001-work-items", AsyncMock(return_value=True)) is None
        remover.remove_records.assert_not_awaited()

    async def test_a_sweep_whose_cursor_does_not_move_stops(self) -> None:
        subject, remover, _ = _reconciler({
            "graphql": [_numbers_page([1], more=True), _numbers_page([], more=True), _numbers_page([2])]},
            [_record("r2", "1001/issues/2")])
        assert await subject.reconcile(make_repo(), "1001-work-items", AsyncMock(return_value=True)) is None
        remover.remove_records.assert_not_awaited()

    async def test_issues_the_listing_missed_are_read_again(self) -> None:
        """Changed after the stored copy, or never stored: both are fetched and stored."""
        stored = [_record("r1", "1001/issues/1", updated_ms=1_000_000), _record("r2", "1001/issues/2", updated_ms=2_000_000)]
        refresh = AsyncMock(return_value=True)
        subject, remover, _ = _reconciler({
            "graphql": [_numbers_page([1, 2, 3], updated={
                1: "1970-01-01T00:16:40Z",   # == stored, same second
                2: "1970-01-01T00:40:00Z",   # newer than stored
                3: "1970-01-01T00:00:05Z"})],  # never stored
            "get_issue": {2: _issue_at("acme/widgets", 2), 3: _issue_at("acme/widgets", 3)}}, stored)
        assert await subject.reconcile(make_repo(), "1001-work-items", refresh) == (3, 3)
        assert [i.html_url.rsplit("/", 1)[1] for i in refresh.call_args.args[0]] == ["2", "3"]
        remover.remove_records.assert_not_awaited()

    async def test_issues_older_than_the_sync_window_are_not_read(self) -> None:
        refresh = AsyncMock(return_value=True)
        subject, _, _ = _reconciler({"graphql": [_numbers_page([3])], "get_issue": {}}, [])
        assert await subject.reconcile(make_repo(), "1001-work-items", refresh, since_ms=10_000) == (1, 3)
        refresh.assert_not_awaited()

    async def test_remove_all_takes_every_stored_ticket(self) -> None:
        stored = [_record("r1", "1001/issues/1"), _record("r2", "1001/issues/2")]
        subject, remover, _ = _reconciler({"graphql": []}, stored)
        await subject.remove_all(make_repo(), "1001-work-items")
        assert [r.id for r in remover.remove_records.call_args.args[0]] == ["r1", "r2"]

    async def test_remove_all_for_pull_requests_takes_only_pull_requests(self) -> None:
        stored = [_record("r1", "1001/pull/1", RecordType.PULL_REQUEST.value), _record("r2", "1001/issues/2")]
        subject, remover, _ = _reconciler({"graphql": []}, stored)
        await subject.remove_all(make_repo(), "1001-pull-requests", "pull")
        assert [r.id for r in remover.remove_records.call_args.args[0]] == ["r1"]

    async def test_a_missed_issue_that_cannot_be_read_makes_the_sweep_unclear(self) -> None:
        subject, remover, _ = _reconciler({
            "graphql": [_numbers_page([1, 2])],
            "get_issue": {1: GitHubResponse(success=False, status_code=502, error="bad gateway")}},
            [_record("r2", "1001/issues/2"), _record("r9", "1001/issues/9")])
        assert await subject.reconcile(make_repo(), "1001-work-items", AsyncMock(return_value=True)) is None
        remover.remove_records.assert_not_awaited()


# --------------------------------------------------------------------- issues paging


def _gh_issue(number: int, updated: int) -> SimpleNamespace:
    ts = datetime.fromtimestamp(updated, tz=timezone.utc)
    return SimpleNamespace(number=number, updated_at=ts, created_at=ts, title=f"I{number}", body="",
                           html_url=f"https://github.com/acme/widgets/issues/{number}", labels=[], assignees=[],
                           user=None, state="open", state_reason=None)


class TestIssuePaging:
    async def test_unchanged_total_skips_the_sweep(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([]))
        c.issue_reconciler.source_total = AsyncMock(return_value=5)
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={"last_sync_time": 1, "issue_total": 5})
        sync._write_checkpoint = AsyncMock()
        assert await sync.fetch_issues_batched(make_repo()) is True
        c.issue_reconciler.reconcile.assert_not_awaited()
        sync._write_checkpoint.assert_not_awaited()

    async def _incremental(self, listed: list, *, since: int, stored_total: int, source_total: int,  # noqa: ANN202
                           stored_top: int | None = None, **extra):
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response(listed))
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        c.issue_reconciler.source_total = AsyncMock(return_value=source_total)
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(
            return_value={"last_sync_time": since * 1000, "issue_total": stored_total,
                          **({"issue_top_number": stored_top} if stored_top is not None else {}), **extra})
        sync._write_checkpoint = AsyncMock()
        assert await sync.fetch_issues_batched(make_repo()) is True
        return c, sync

    async def test_the_issue_listed_again_at_the_checkpoint_second_is_not_counted_as_new(self) -> None:
        """GitHub's `since` is inclusive, so the newest issue (never edited since it was made) comes
        back every sync. It is already in the stored total: counting it forced a sweep each time."""
        c, _ = await self._incremental([_gh_issue(5, 1000)], since=1000, stored_total=5, source_total=5, stored_top=5)
        c.issue_reconciler.reconcile.assert_not_awaited()

    async def test_an_issue_made_after_the_checkpoint_is_counted_and_needs_no_sweep(self) -> None:
        c, sync = await self._incremental([_gh_issue(6, 1001)], since=1000, stored_total=5, source_total=6)
        c.issue_reconciler.reconcile.assert_not_awaited()
        (_group, written), _ = sync._write_checkpoint.await_args
        assert written["issue_total"] == 6 and written["last_sync_time"] == 1001 * 1000

    async def test_a_removal_beside_the_listed_again_issue_still_sweeps(self) -> None:
        """Detection is unchanged: the total fell by one, nothing was created, so the sweep runs."""
        c, _ = await self._incremental([_gh_issue(5, 1000)], since=1000, stored_total=5, source_total=4)
        c.issue_reconciler.reconcile.assert_awaited_once()

    async def test_a_listing_of_more_than_one_page_sweeps_though_the_totals_match(self) -> None:
        """Page 1 is 100 PR stubs (#102-#201); new issue #101 moved onto it while it was read, and
        #3 was deleted. Page 2 is empty, so 5 + 0 created == 5 matched and #3 stayed."""
        stubs = []
        for n in range(102, 202):
            stub = _gh_issue(n, 3000)
            stub.html_url = f"https://github.com/acme/widgets/pull/{n}"
            stubs.append(stub)
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(side_effect=[ok_response(stubs), ok_response([])])
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        c.issue_reconciler.source_total = AsyncMock(return_value=5)
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(
            return_value={"last_sync_time": 1000 * 1000, "issue_total": 5, "issue_top_number": 100})
        sync._write_checkpoint = AsyncMock()
        assert await sync.fetch_issues_batched(make_repo()) is True
        c.issue_reconciler.reconcile.assert_awaited_once()

    async def test_a_removal_hidden_by_a_new_issue_still_sweeps(self) -> None:
        """One issue made, one deleted: the total is unchanged but the created count is 1."""
        c, _ = await self._incremental(
            [_gh_issue(5, 1000), _gh_issue(6, 1001)], since=1000, stored_total=5, source_total=5)
        c.issue_reconciler.reconcile.assert_awaited_once()

    async def test_the_watermark_moves_past_pr_stubs_the_listing_skips(self) -> None:
        """Only issues moved the watermark, so every PR updated after the newest issue was listed
        again each sync. The PR listing has its own checkpoint, so nothing needs the stubs."""
        stub = _gh_issue(9, 2000)
        stub.html_url = "https://github.com/acme/widgets/pull/9"
        c, sync = await self._incremental([stub], since=1000, stored_total=5, source_total=5, stored_top=5)
        c.data_entities_processor.on_new_records.assert_not_awaited()
        sync._write_checkpoint.assert_awaited_once()
        (_group, written), _ = sync._write_checkpoint.await_args
        assert written["last_sync_time"] == 2000 * 1000
        assert written["issue_top_number"] == 9  # PRs share the issue numbering
        c.issue_reconciler.reconcile.assert_not_awaited()

    async def test_an_issue_transferred_in_is_counted_by_its_number_not_its_age(self) -> None:
        """A transferred issue keeps its created_at but takes the next number here. One transferred
        out and one in leaves the total unchanged: the created count must be 1 so the sweep runs."""
        moved = _gh_issue(7, 1001)
        moved.created_at = datetime.fromtimestamp(10, tz=timezone.utc)
        c, _ = await self._incremental(
            [moved, _gh_issue(5, 1000)], since=1000, stored_total=5, source_total=5, stored_top=6)
        c.issue_reconciler.reconcile.assert_awaited_once()

    async def test_listed_again_issue_below_the_stored_top_is_not_counted(self) -> None:
        c, sync = await self._incremental(
            [_gh_issue(5, 1000)], since=1000, stored_total=5, source_total=5, stored_top=5)
        c.issue_reconciler.reconcile.assert_not_awaited()

    async def test_an_issue_made_in_the_checkpoint_second_is_counted_by_number(self) -> None:
        """Was missed by the creation-time rule: a deletion beside it hid itself."""
        c, _ = await self._incremental(
            [_gh_issue(6, 1000), _gh_issue(5, 1000)], since=1000, stored_total=5, source_total=5, stored_top=5)
        c.issue_reconciler.reconcile.assert_awaited_once()

    async def test_pr_numbers_between_issues_do_not_count(self) -> None:
        stub = _gh_issue(6, 1001)
        stub.html_url = "https://github.com/acme/widgets/pull/6"
        c, sync = await self._incremental(
            [_gh_issue(7, 1002), stub], since=1000, stored_total=5, source_total=6, stored_top=5)
        c.issue_reconciler.reconcile.assert_not_awaited()
        (_g, written), _ = sync._write_checkpoint.await_args
        assert written["issue_top_number"] == 7 and written["issue_total"] == 6

    async def test_without_a_stored_top_the_issue_listed_again_counts_and_sweeps_once(self) -> None:
        """A checkpoint from before the top was kept (the first sync after an upgrade): count as
        before, at or after the checkpoint second. The overcount costs one sweep; undercounting
        could let a removal beside a transfer-in go unseen. The top is stored for next time."""
        c, sync = await self._incremental([_gh_issue(5, 1000)], since=1000, stored_total=5, source_total=5)
        c.issue_reconciler.reconcile.assert_awaited_once()
        (_g, written), _ = sync._write_checkpoint.await_args
        assert written["issue_top_number"] == 5

    async def test_a_stored_top_that_is_not_a_number_is_ignored(self) -> None:
        """Only a damaged store holds one; comparing it with an int must not stop the issue sync."""
        c, sync = await self._incremental(
            [_gh_issue(5, 1000)], since=1000, stored_total=5, source_total=5, stored_top="1")
        c.issue_reconciler.reconcile.assert_awaited_once()
        (_g, written), _ = sync._write_checkpoint.await_args
        assert written["issue_top_number"] == 5

    async def test_a_resumed_listing_keeps_its_top_and_sweeps(self) -> None:
        """Stopped after page 1 listed #9 (new, counted once); the resume must not lose the top."""
        resume = {"listing_resume_page": 2, "listing_resume_since": 1000 * 1000, "listing_resume_created": 1,
                  "listing_resume_top": 9, "listing_resume_watermark": 1005 * 1000}
        c, sync = await self._incremental(
            [_gh_issue(5, 1000)], since=1000, stored_total=5, source_total=6, stored_top=5, **resume)
        c.issue_reconciler.reconcile.assert_awaited_once()  # a resumed listing never trusts the count
        (_g, written), _ = sync._write_checkpoint.await_args
        assert written["issue_top_number"] == 9 and written["listing_resume_top"] is None

    async def test_a_resumed_listing_sweeps_though_the_totals_match(self) -> None:
        """Stopped on page 2; then #10 was made (it sorts onto page 1, read before the stop) and
        #3 deleted. Pages 2 on show neither, so 5 + 0 created == 5 matched and #3 stayed."""
        resume = {"listing_resume_page": 2, "listing_resume_since": 1000 * 1000, "listing_resume_created": 0,
                  "listing_resume_top": 9, "listing_resume_watermark": 1005 * 1000}
        c, _ = await self._incremental(
            [_gh_issue(4, 1001)], since=1000, stored_total=5, source_total=5, stored_top=9, **resume)
        c.issue_reconciler.reconcile.assert_awaited_once()

    async def test_without_a_stored_top_a_listing_alone_stores_no_top(self) -> None:
        """The listing shows only issues changed since the checkpoint; an older, higher number
        it did not read would be counted as new later. Without a sweep, keep counting by age."""
        c, sync = await self._incremental([_gh_issue(6, 1001)], since=1000, stored_total=5, source_total=6)
        c.issue_reconciler.reconcile.assert_not_awaited()
        (_g, written), _ = sync._write_checkpoint.await_args
        assert "issue_top_number" not in written

    async def test_without_a_stored_top_a_sweep_stores_its_highest_number(self) -> None:
        c = make_mock_connector()
        c.issue_reconciler.reconcile = AsyncMock(return_value=(5, 12))
        c.runtime.ds_call = AsyncMock(return_value=ok_response([_gh_issue(5, 1000)]))
        c.comments.clean_github_content = AsyncMock(return_value=("", []))
        c.indexing_filters = None
        c.issue_reconciler.source_total = AsyncMock(return_value=5)
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={"last_sync_time": 1000 * 1000, "issue_total": 5})
        sync._write_checkpoint = AsyncMock()
        assert await sync.fetch_issues_batched(make_repo()) is True
        c.issue_reconciler.reconcile.assert_awaited_once()
        (_g, written), _ = sync._write_checkpoint.await_args
        assert written["issue_top_number"] == 12 and written["issue_total"] == 5

    async def test_unknown_total_fails_the_step_and_removes_nothing(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_response([]))
        c.issue_reconciler.source_total = AsyncMock(return_value=None)
        sync = IssuesSync(c)
        sync._read_checkpoint = AsyncMock(return_value={})
        sync._write_checkpoint = AsyncMock()
        assert await sync.fetch_issues_batched(make_repo()) is False
        c.issue_reconciler.reconcile.assert_not_awaited()


async def test_stored_attachments_are_kept_through_a_full_sync_and_url_keys_removed() -> None:
    """A full sync unlinks what it did not write, and no listing writes a file linked from a
    comment: those are noted as kept. Records keyed by the URL alone are removed."""
    c = make_mock_connector()
    url = "https://github.com/user-attachments/files/1/notes.txt"
    keyed = _record("a1", f"{url}#1001/issues/5", RecordType.FILE.value)
    legacy = _record("a2", url, RecordType.FILE.value)
    other = _record("f1", "/1001/blob/README.md", RecordType.FILE.value)
    ticket = _record("t1", "1001/issues/5")
    legacy.parent_external_record_id = "1001/issues/5"
    c.data_entities_processor.get_records_in_record_group = AsyncMock(return_value=[keyed, legacy, other, ticket])
    c.data_entities_processor.note_kept_records = MagicMock()
    order: list[str] = []
    c.data_entities_processor.reindex_existing_records = AsyncMock(side_effect=lambda r: order.append("reindex"))
    c.record_remover.remove_records = AsyncMock(side_effect=lambda r: order.append("remove"))
    await CommentsHelper(c).settle_stored_attachments("1001-work-items")
    c.data_entities_processor.note_kept_records.assert_called_once_with(c.connector_id, ["a1"], access_read=True)
    c.record_remover.remove_records.assert_awaited_once_with([legacy])
    # The parent is streamed again, which writes the keyed record; queued first, so a
    # failure leaves the old record for the next sync to try again.
    c.data_entities_processor.reindex_existing_records.assert_awaited_once_with([ticket])
    assert order == ["reindex", "remove"]


async def test_a_full_sync_or_the_first_sync_of_this_version_settles_attachments() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=ok_response([]))
    c.issue_reconciler.source_total = AsyncMock(return_value=0)
    sync = IssuesSync(c)
    sync._read_checkpoint = AsyncMock(return_value={})  # no issue total: full sync or upgrade
    sync._write_checkpoint = AsyncMock()
    await sync.fetch_issues_batched(make_repo(repo_id=1001))
    groups = [call.args[0] for call in c.comments.settle_stored_attachments.await_args_list]
    assert groups == ["1001-work-items", "1001-pull-requests"]


async def test_an_ordinary_incremental_sync_does_not_scan_attachments() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=ok_response([]))
    c.issue_reconciler.source_total = AsyncMock(return_value=5)
    sync = IssuesSync(c)
    sync._read_checkpoint = AsyncMock(return_value={"last_sync_time": 1, "issue_total": 5})
    sync._write_checkpoint = AsyncMock()
    await sync.fetch_issues_batched(make_repo())
    c.comments.settle_stored_attachments.assert_not_awaited()


def test_full_sync_coverage_names_the_sync_window() -> None:
    """An issue last updated before the window is not listed, not gone."""
    from app.connectors.core.registry.filters import Filter, SyncFilterKey

    c = GitHubTeamsConnector.__new__(GitHubTeamsConnector)
    c.sync_filters = FilterCollection()
    c.projects = SimpleNamespace(failures=[])
    assert GitHubTeamsConnector.full_sync_coverage(c).window_start_ms is None
    start = 1_790_000_000_000
    c.sync_filters = FilterCollection(filters=[Filter(
        key=SyncFilterKey.MODIFIED.value, type="datetime", operator="is_after", value={"start": start, "end": None})])
    coverage = GitHubTeamsConnector.full_sync_coverage(c)
    assert coverage.complete is True and coverage.window_start_ms == start


async def test_issues_turned_off_hide_every_issue_without_failing_the_sync() -> None:
    """GitHub answers 410 for the listing of a repository with issues turned off."""
    c = make_mock_connector()
    c.issue_reconciler.remove_all = AsyncMock()
    c.record_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time": 1})
    c.record_sync_point.update_sync_point = AsyncMock()
    c.comments.settle_stored_attachments = AsyncMock()
    repo = make_repo()
    repo.has_issues = False
    sync = IssuesSync(c)
    assert await sync.fetch_issues_batched(repo) is True
    c.issue_reconciler.remove_all.assert_awaited_once_with(repo, f"{repo.id}-work-items")
    # The watermark goes, so turning issues on reads them all; the PR group is settled once.
    c.record_sync_point.update_sync_point.assert_awaited_once_with(ANY, {"issue_total": 0})
    c.comments.settle_stored_attachments.assert_awaited_once_with(f"{repo.id}-pull-requests")
    c.runtime.ds_call.assert_not_called()

    c.record_sync_point.read_sync_point.return_value = {"issue_total": 0}
    assert await sync.fetch_issues_batched(repo) is True
    c.comments.settle_stored_attachments.assert_awaited_once()


def test_pull_request_watermark_is_inclusive() -> None:
    sync = PullRequestsSync(make_mock_connector())
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert sync._is_after(SimpleNamespace(updated_at=at), at) is True


# --------------------------------------------------------------------- scope resolution


def _filters(**values: list[str]) -> FilterCollection:
    return FilterCollection.from_dict({k: {"operator": "in", "type": "select", "value": v} for k, v in values.items()})


class TestScopeResolution:
    async def test_a_404_is_a_definite_answer(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _filters(repo_ids=["acme/widgets"])
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Not Found", status_code=404))
        repos, complete = await ProjectsSync(c).resolve_repo_scope()
        assert repos == [] and complete is True

    async def test_a_5xx_leaves_the_scope_unknown(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _filters(repo_ids=["acme/widgets"])
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Bad Gateway", status_code=502))
        repos, complete = await ProjectsSync(c).resolve_repo_scope()
        assert repos == [] and complete is False

    async def test_removal_runs_only_on_a_complete_scope(self) -> None:
        c = make_mock_connector()
        sync = ProjectsSync(c)
        sync.resolve_repo_scope = AsyncMock(return_value=([], False))
        await sync.sync_all_repos()
        c.repo_scope.remove_out_of_scope.assert_not_awaited()
        assert sync.failures
        sync.resolve_repo_scope = AsyncMock(return_value=([], True))
        await sync.sync_all_repos()
        c.repo_scope.remove_out_of_scope.assert_awaited_once_with(set(), sync._still_in_scope, c.run_state.note)
        c.repo_scope.remove_empty_orgs.assert_awaited_once_with(set())

    async def test_a_hide_notice_from_an_earlier_run_does_not_silence_this_ones_gone_notice(self) -> None:
        c = make_mock_connector()
        sync = ProjectsSync(c)
        c.repo_scope.hidden_names = {"acme/widgets"}  # hidden by the previous run

        async def _resolve() -> tuple[list, bool]:
            sync._gone_by_name.append("acme/widgets")
            return [], False

        sync.resolve_repo_scope = _resolve
        await sync.sync_all_repos()
        assert any("acme/widgets" in n and "no longer readable" in n for n in c.run_state.problems)

    async def test_a_failed_removal_still_syncs_the_repositories_in_scope(self) -> None:
        c = make_mock_connector()
        sync = ProjectsSync(c)
        sync.resolve_repo_scope = AsyncMock(return_value=([make_repo()], True))
        sync._sync_repo = AsyncMock(return_value=True)
        c.repo_scope.remove_out_of_scope = AsyncMock(side_effect=RuntimeError("cascade delete failed"))
        await sync.sync_all_repos()
        sync._sync_repo.assert_awaited_once()
        assert any("cascade delete failed" in f for f in sync.failures)
        c.repo_scope.remove_empty_orgs.assert_not_awaited()

    async def test_old_org_groups_go_only_after_every_repository_synced(self) -> None:
        """A repository transferred to another org still sits under its old org group
        until its own sync moves it; deleting that group first took the repository."""
        c = make_mock_connector()
        sync = ProjectsSync(c)
        order: list[str] = []
        sync.resolve_repo_scope = AsyncMock(return_value=([make_repo()], True))
        sync._sync_repo = AsyncMock(side_effect=lambda r: order.append("repo") or True)
        sync._flush_org_record_groups = AsyncMock()
        c.repo_scope.remove_empty_orgs = AsyncMock(side_effect=lambda ids: order.append("orgs"))
        await sync.sync_all_repos()
        assert order == ["repo", "orgs"]

    async def test_old_org_groups_stay_when_a_repository_did_not_sync(self) -> None:
        c = make_mock_connector()
        sync = ProjectsSync(c)
        sync.resolve_repo_scope = AsyncMock(return_value=([make_repo()], True))
        sync._sync_repo = AsyncMock(return_value=False)
        sync._flush_org_record_groups = AsyncMock()
        await sync.sync_all_repos()
        c.repo_scope.remove_empty_orgs.assert_not_awaited()

    async def test_a_repository_the_listing_dropped_but_github_still_serves_is_kept(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _filters(org_ids=["acme"])
        c.runtime.ds_call = AsyncMock(return_value=ok_response(make_repo(repo_id=7, name="live")))
        assert await ProjectsSync(c)._still_in_scope(7) is True

    async def test_a_repository_the_filter_no_longer_names_is_out(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _filters(repo_ids=["acme/other"])
        c.runtime.ds_call = AsyncMock(return_value=ok_response(make_repo(repo_id=7, name="widgets")))
        assert await ProjectsSync(c)._still_in_scope(7) is False

    @pytest.mark.parametrize(("filters", "kept"), [
        # The org filter still applies when a repository is excluded.
        ({"org_ids": ("in", ["acme"]), "repo_ids": ("not_in", ["acme/x"])}, False),
        ({"org_ids": ("not_in", ["beta"]), "repo_ids": ("not_in", ["acme/x"])}, False),
        ({"org_ids": ("in", ["beta"]), "repo_ids": ("not_in", ["acme/x"])}, True),
        ({"org_ids": ("in", ["beta"]), "repo_ids": ("not_in", ["beta/foo"])}, False),
        ({"repo_ids": ("not_in", ["acme/x"])}, True),
    ])
    async def test_both_filters_decide_whether_a_repository_is_still_in_scope(
        self, filters: dict[str, tuple[str, list[str]]], kept: bool,
    ) -> None:
        c = make_mock_connector()
        # An exclusion needs a list type; older configurations carry one.
        types = {"org_ids": "multiselect", "repo_ids": "list"}
        c.sync_filters = FilterCollection.from_dict(
            {k: {"operator": op, "type": types[k], "value": v} for k, (op, v) in filters.items()})
        assert len(c.sync_filters.filters) == len(filters)
        foo = make_repo(repo_id=7, name="foo")
        foo.full_name, foo.owner.login = "beta/foo", "beta"
        c.runtime.ds_call = AsyncMock(return_value=ok_response(foo))
        assert await ProjectsSync(c)._still_in_scope(7) is kept

    async def test_no_answer_is_not_a_removal(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _filters(repo_ids=["acme/widgets"])
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Bad Gateway", status_code=502))
        assert await ProjectsSync(c)._still_in_scope(7) is None
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Not Found", status_code=404))
        assert await ProjectsSync(c)._still_in_scope(7, "acme/widgets") == REPO_MISSING

    async def test_a_404_for_a_repository_the_filter_dropped_is_out(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _filters(repo_ids=["acme/other"])
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Not Found", status_code=404))
        assert await ProjectsSync(c)._still_in_scope(7, "acme/widgets") is False

    async def test_a_404_without_a_stored_name_is_hidden_not_removed(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _filters(repo_ids=["acme/other"])
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Not Found", status_code=404))
        assert await ProjectsSync(c)._still_in_scope(7) == REPO_MISSING

    async def test_a_403_is_never_a_missing_repository(self) -> None:
        """An SSO or permission refusal says nothing about the repository being gone."""
        c = make_mock_connector()
        c.sync_filters = _filters(repo_ids=["acme/widgets"])
        c.runtime.ds_call = AsyncMock(return_value=failed_response("Resource protected by SAML", status_code=403))
        assert await ProjectsSync(c)._still_in_scope(7, "acme/widgets") is None


class TestConnectorGuards:
    def _connector(self, filters: FilterCollection | None) -> GitHubTeamsConnector:
        c = GitHubTeamsConnector.__new__(GitHubTeamsConnector)
        c.sync_filters = filters
        return c

    def test_no_repository_filter_refuses_to_sync_everything(self) -> None:
        with pytest.raises(RuntimeError):
            self._connector(FilterCollection())._require_scope_filter()
        with pytest.raises(RuntimeError):
            self._connector(None)._require_scope_filter()

    def test_a_repository_filter_is_enough(self) -> None:
        self._connector(_filters(repo_ids=["acme/widgets"]))._require_scope_filter()

    @pytest.mark.parametrize(("public_email", "bound", "linked"), [
        (None, "it@acme.com", "it@acme.com"),  # private email: the one user sync bound
        ("me@gmail.example", "it@acme.com", "it@acme.com"),  # the bound one holds the grants
        ("me@acme.com", None, "me@acme.com"),  # nothing bound: the public one, as before
    ])
    async def test_the_connected_account_is_linked_through_the_email_its_grants_carry(
        self, public_email, bound, linked,
    ) -> None:
        c = self._connector(None)
        c.data_source = MagicMock()
        c.runtime = MagicMock()
        c.runtime.ds_call = AsyncMock(return_value=ok_response(SimpleNamespace(email=public_email, id=77)))
        c.users = MagicMock()
        c.users.resolved_email = MagicMock(return_value=bound)
        c.users.listing = listing = MagicMock()
        c.register_authenticated_source_user = AsyncMock()
        c.drop_authenticator_link_if_listed = AsyncMock()
        await c._register_authenticated_identity()
        c.drop_authenticator_link_if_listed.assert_awaited_once_with(listing)
        c.users.resolved_email.assert_called_once_with(77)
        c.register_authenticated_source_user.assert_awaited_once_with(
            linked, "77", listing=listing,
        )

    @pytest.mark.parametrize(("linked", "unlinked"), [("55", True), ("77", False), (None, False),
                                                      (RuntimeError("graph down"), False)],
                             ids=["linked_to_another_account", "linked_to_this_account", "no_link", "link_unread"])
    async def test_an_account_this_run_did_not_bind_is_not_registered(self, linked, unlinked) -> None:
        """GET /user answers account 77 with no public email and this run's user sync bound none (a lookup that
        failed is retried next sync): the email is unknown, not hidden, so 77 is not registered. A link to another
        account (55) means the credentials moved, so it goes; a link to 77, none, or one that cannot be read stays."""
        c = self._connector(None)
        c.data_source = MagicMock()
        c.runtime = MagicMock()
        c.runtime.ds_call = AsyncMock(return_value=ok_response(SimpleNamespace(email=None, id=77)))
        c.users = MagicMock()
        c.users.resolved_email = MagicMock(return_value=None)
        c.register_authenticated_source_user = AsyncMock()
        c.drop_authenticator_link_if_listed = AsyncMock()      # the listing's removal pass, which never links
        c.connector_id, c.created_by, c.logger = "gh-1", "user-1", MagicMock()
        c.data_entities_processor = MagicMock()
        c.data_entities_processor.get_linked_source_user_id = (
            AsyncMock(side_effect=linked) if isinstance(linked, Exception) else AsyncMock(return_value=linked))
        c.data_entities_processor.unlink_authenticator = AsyncMock()
        await GitHubTeamsConnector._register_authenticated_identity(c)
        c.register_authenticated_source_user.assert_not_awaited()
        assert c.data_entities_processor.unlink_authenticator.await_count == (1 if unlinked else 0)


async def test_a_code_prune_that_fails_holds_the_checkpoint_back() -> None:
    from app.connectors.sources.github_teams.repos import ReposSync
    c = make_mock_connector()
    sync = ReposSync(c)
    sync._list_code_records_by_path = AsyncMock(side_effect=[{"a.py": "r1", "b.py": "r2"}, {}])
    sync._is_excluded_path = MagicMock(return_value=False)
    c.data_entities_processor.on_records_deleted_cascade = AsyncMock(side_effect=RuntimeError("store down"))
    assert await sync._prune_deleted_paths(make_repo(), {"a.py"}) is False
    c.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    sync._list_code_records_by_path = AsyncMock(side_effect=[{"a.py": "r1", "b.py": "r2"}, {}])
    assert await sync._prune_deleted_paths(make_repo(), {"a.py"}) is True


# --------------------------------------------------------------------- transport, images, attachments


def test_dropped_connections_are_retried() -> None:
    for name in ("ConnectError", "ReadTimeout", "RemoteProtocolError"):
        assert RuntimeHelper._is_retryable_error(GitHubResponse(success=False, exception_type=name)) is True
    assert RuntimeHelper._is_retryable_error(GitHubResponse(success=False, exception_type="TimeoutError")) is False
    assert RuntimeHelper._is_retryable_error(GitHubResponse(success=False, status_code=404, exception_type="X")) is False


async def test_image_download_stops_at_the_limit(monkeypatch) -> None:
    sent = {"bytes": 0}

    async def body() -> AsyncIterator[bytes]:
        for _ in range(64):
            sent["bytes"] += 65536
            yield b"\x00" * 65536

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body())

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.sources.external.github.github_async.httpx.AsyncClient",
        lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(handler)}),
    )
    client = MagicMock()
    client.get_client.return_value.get_token.return_value = "t"
    res = await GitHubAsyncDataSource(client).get_img_bytes("https://github.com/user-attachments/assets/x", max_bytes=200_000)
    assert res.success is False
    assert sent["bytes"] < 1_000_000


def test_attachment_key_names_url_and_parent() -> None:
    key = attachment_key("https://github.com/user-attachments/files/1/a.pdf", "1001/issues/7")
    assert key == "https://github.com/user-attachments/files/1/a.pdf#1001/issues/7"
    assert attachment_url(key) == "https://github.com/user-attachments/files/1/a.pdf"
    assert attachment_url("https://github.com/user-attachments/files/1/a.pdf") == "https://github.com/user-attachments/files/1/a.pdf"


async def test_unlinked_and_url_keyed_attachments_are_removed() -> None:
    c = make_mock_connector()
    url = "https://github.com/user-attachments/files/1/a.pdf"
    kept = _record("k", attachment_key(url, "1001/issues/1"), RecordType.FILE.value)
    legacy = _record("l", url, RecordType.FILE.value)
    unlinked = _record("u", attachment_key("https://github.com/user-attachments/files/2/b.pdf", "1001/issues/1"), RecordType.FILE.value)
    sub_issue = _record("s", "1001/issues/2")
    c.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[kept, legacy, unlinked, sub_issue])
    await CommentsHelper(c).remove_unlinked_attachments(_record("p", "1001/issues/1"), {kept.external_record_id})
    removed = [r.id for r in c.record_remover.remove_records.call_args.args[0]]
    assert removed == ["l", "u"]


async def test_attachments_and_images_are_fetched_without_the_token(monkeypatch) -> None:
    """github.com/user-attachments answers an API token with 404; the token must not go there."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, content=b"data")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.sources.external.github.github_async.httpx.AsyncClient",
        lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(handler)}),
    )
    client = MagicMock()
    client.get_client.return_value.get_token.return_value = "secret-token"
    ds = GitHubAsyncDataSource(client)
    assert (await ds.get_img_bytes("https://github.com/user-attachments/assets/x")).data == b"data"
    chunks = [c async for c in ds.get_attachment_files_content("https://github.com/user-attachments/files/1/a.txt")]
    assert b"".join(chunks) == b"data"
    assert seen == [None, None]


class TestStubTitlesFromBeforeLinksStoppedCarryingThem:
    """A stub stored before a link to another repository stopped carrying the linked title is named by its id."""

    CONNECTOR = "github-conn-1"  # the id the mock connector carries

    async def _settle(self, records: list[SimpleNamespace]) -> MagicMock:
        c = make_mock_connector()
        assert c.connector_id == self.CONNECTOR
        c.data_entities_processor.get_records_in_record_group = AsyncMock(return_value=records)
        c.data_entities_processor.note_kept_records = MagicMock()
        c.data_entities_processor.batch_update_nodes = AsyncMock()
        await CommentsHelper(c).settle_stored_attachments("1001-work-items")
        return c

    def _stub(self, rid: str, external_id: str, name: str, connector_id: str | None = None) -> SimpleNamespace:
        return _record(rid, external_id, name=name, placeholder=True, connector_id=connector_id or self.CONNECTOR)

    async def test_a_stub_of_another_repository_is_named_by_its_id(self) -> None:
        c = await self._settle([self._stub("s1", "2002/issues/7", "Acquire Contoso (board only)")])
        c.data_entities_processor.batch_update_nodes.assert_awaited_once_with(
            [{"id": "s1", "recordName": "2002/issues/7"}], "records",
        )

    async def test_an_id_that_names_no_repository_counts_as_another_one(self) -> None:
        c = await self._settle([self._stub("s1", "orphan", "A title")])
        c.data_entities_processor.batch_update_nodes.assert_awaited_once_with(
            [{"id": "s1", "recordName": "orphan"}], "records",
        )

    async def test_a_stub_of_the_same_repository_keeps_its_title(self) -> None:
        c = await self._settle([self._stub("s1", "1001/issues/7", "Same repository")])
        c.data_entities_processor.batch_update_nodes.assert_not_awaited()

    async def test_a_real_record_and_another_connectors_stub_are_left_alone(self) -> None:
        real = _record("r1", "2002/issues/7", name="Real issue", connector_id=self.CONNECTOR)
        elsewhere = self._stub("s2", "2002/issues/8", "Other connector", connector_id="other")
        c = await self._settle([real, elsewhere])
        c.data_entities_processor.batch_update_nodes.assert_not_awaited()

    async def test_a_second_run_has_nothing_to_rename(self) -> None:
        c = await self._settle([self._stub("s1", "2002/issues/7", "2002/issues/7")])
        c.data_entities_processor.batch_update_nodes.assert_not_awaited()

    async def test_a_failed_write_does_not_fail_the_settle(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.get_records_in_record_group = AsyncMock(
            return_value=[self._stub("s1", "2002/issues/7", "A title")]
        )
        c.data_entities_processor.note_kept_records = MagicMock()
        c.data_entities_processor.batch_update_nodes = AsyncMock(side_effect=RuntimeError("down"))
        await CommentsHelper(c).settle_stored_attachments("1001-work-items")
        c.data_entities_processor.note_kept_records.assert_called_once()


def test_a_full_sync_with_a_failed_step_reports_incomplete_coverage() -> None:
    """Without it the platform unlinks what the failed repository did not write."""
    c = GitHubTeamsConnector.__new__(GitHubTeamsConnector)
    c.sync_filters = FilterCollection()
    c.projects = SimpleNamespace(failures=["org/b: boom"])
    assert GitHubTeamsConnector.full_sync_coverage(c).complete is False


def test_the_incomplete_error_is_the_platforms_and_the_notice_class() -> None:
    """Raised as the notice class alone, the runner took the run for cut off and owed a full sync every time."""
    from app.connectors.core.base.connector.connector_service import IncompleteSyncError
    from app.connectors.core.base.connector.failure_notices import SyncIncompleteError
    from app.connectors.sources.github_teams.connector import GitHubSyncIncompleteError

    assert issubclass(GitHubSyncIncompleteError, IncompleteSyncError)
    assert issubclass(GitHubSyncIncompleteError, SyncIncompleteError)


async def test_run_sync_raises_the_platforms_incomplete_error_when_a_repo_failed() -> None:
    from app.connectors.core.base.connector.connector_service import IncompleteSyncError

    for cls in (GitHubTeamsConnector, GithubConnector):
        c = cls.__new__(cls)
        c.run_state = SyncRunState()
        c.logger = MagicMock()
        c.record_sync_point = MagicMock()
        c.data_entities_processor = MagicMock(withdraw_team_app_edge=AsyncMock())
        c.repos = MagicMock()
        c.repos.timestamps.cancel = AsyncMock()
        c.runtime = MagicMock()
        c.runtime.refresh_token_if_needed = AsyncMock()
        c.runtime.log_rate_budget = AsyncMock()
        c.users = MagicMock()
        c.users.sync_users = AsyncMock()
        c.drop_authenticator_link_if_listed = AsyncMock()
        c._register_authenticated_identity = AsyncMock()
        c._require_scope_filter = MagicMock()
        c.creator_email = "a@b.c"
        c.ensure_creator_user_app_relation = AsyncMock()
        c.projects = MagicMock()
        c.projects.sync_all_repos = AsyncMock()
        c.projects.failures = ["org/b: boom"]
        c.config_service, c.connector_id = MagicMock(), "c1"
        with patch(f"{cls.__module__}.load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection()))), \
                patch.object(cls, "notify", AsyncMock(), create=True), \
                pytest.raises(IncompleteSyncError):
            await cls.run_sync(c)


async def test_evicting_a_repository_removes_its_local_copy_only(tmp_path) -> None:
    """A repository taken out of the connector drops its git copy at once, not when it ages out; another stays."""
    from app.connectors.core.base.content_cache import layout
    from app.connectors.sources.github_teams.git_sync import GitSync

    c = SimpleNamespace(data_entities_processor=SimpleNamespace(org_id="org"), connector_id="conn")
    git = GitSync(SimpleNamespace(c=c), cache_root=tmp_path / "cache", scratch_root=tmp_path / "scratch", environ={})
    gone, kept = layout.repo_dir(git.cache_root, git.key_of(1)), layout.repo_dir(git.cache_root, git.key_of(2))
    for d in (gone, kept):
        (d / "repo").mkdir(parents=True)
    await git.evict("1")
    assert not gone.exists() and kept.exists()
    await git.evict("3")  # never cached: nothing to do, nothing raised
