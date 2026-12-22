"""Branch selection for GitLab code sync.

The admin may pick any branch in the "Branch" sync filter; unset keeps the
project's default branch. Record ids always name HEAD (they were GitLab's
``webPath`` of a HEAD walk before branches could be picked), so picking or
switching a branch updates records in place instead of creating a second set.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.gitlab.filters import FiltersHelper
from app.connectors.sources.gitlab.repos import ReposSync, WalkOutcome
from app.modules.parsers.code_parser.path_policy import EXCLUDE_MEANING_VERSION
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource

from .conftest import branch_res, make_mock_connector

pytestmark = pytest.mark.anyio

_PROJECT_ID = 42
_PROJECT_PATH = "ns/proj"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _branch_filters(value: object) -> FilterCollection:
    return FilterCollection.model_validate({"filters": [{
        "key": SyncFilterKey.BRANCH.value, "type": "select", "operator": "in", "value": value,
    }]})


def _routed(sync_filters: FilterCollection | None, checkpoint: tuple) -> tuple[MagicMock, ReposSync]:
    c = make_mock_connector()
    c.sync_filters = sync_filters
    c.runtime.ds_call = AsyncMock(return_value=branch_res("head-sha"))
    repos = ReposSync(c)
    repos._load_linguist_exclusions = AsyncMock(return_value=None)
    repos._get_code_repo_checkpoint = AsyncMock(return_value=checkpoint)
    repos._update_code_repo_checkpoint = AsyncMock()
    repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.COMPLETE)
    repos._sync_repo_incremental = AsyncMock(return_value=True)
    repos._keep_stored_code = AsyncMock()
    return c, repos


def _page(trees: list[dict], blobs: list[dict]) -> MagicMock:
    body = {"data": {"project": {"repository": {"paginatedTree": {
        "nodes": [{"trees": {"nodes": trees}, "blobs": {"nodes": blobs}}],
        "pageInfo": {"hasNextPage": False, "endCursor": ""},
    }}}}}
    return MagicMock(success=True, error=None, data=json.dumps(body))


class TestSyncRouting:
    async def test_unset_branch_walks_the_default_branch_at_its_head_commit(self) -> None:
        c, repos = _routed(None, (None, None, None))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        assert c.runtime.ds_call.await_args.kwargs["branch"] == "main"
        repos._sync_repo_full.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH, "head-sha")
        repos._update_code_repo_checkpoint.assert_awaited_once_with(
            _PROJECT_ID, "head-sha", _PROJECT_PATH, "main", stamp=True,
        )

    async def test_chosen_branch_is_walked_at_its_head_commit(self) -> None:
        c, repos = _routed(_branch_filters(["release/2.x"]), (None, None, None))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        assert c.runtime.ds_call.await_args.kwargs["branch"] == "release/2.x"
        repos._sync_repo_full.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH, "head-sha")
        repos._update_code_repo_checkpoint.assert_awaited_once_with(
            _PROJECT_ID, "head-sha", _PROJECT_PATH, "release/2.x", stamp=True,
        )

    async def test_switching_branch_syncs_the_difference(self) -> None:
        _c, repos = _routed(_branch_filters(["release/2.x"]), ("old-sha", _PROJECT_PATH, "main"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_incremental.assert_awaited_once_with(
            _PROJECT_ID, _PROJECT_PATH, "old-sha", "head-sha",
        )
        repos._sync_repo_full.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_awaited_once_with(
            _PROJECT_ID, "head-sha", _PROJECT_PATH, "release/2.x", stamp=True,
        )

    async def test_switching_branch_falls_back_to_a_walk_at_its_head(self) -> None:
        _c, repos = _routed(_branch_filters(["release/2.x"]), ("old-sha", _PROJECT_PATH, "main"))
        repos._sync_repo_incremental = AsyncMock(return_value=False)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH, "head-sha")
        repos._update_code_repo_checkpoint.assert_awaited_once_with(
            _PROJECT_ID, "head-sha", _PROJECT_PATH, "release/2.x", stamp=True,
        )

    async def test_switching_to_a_branch_at_the_same_commit_only_moves_the_checkpoint(self) -> None:
        _c, repos = _routed(_branch_filters(["release/2.x"]), ("head-sha", _PROJECT_PATH, "main"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_incremental.assert_not_awaited()
        repos._sync_repo_full.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_awaited_once_with(
            _PROJECT_ID, "head-sha", _PROJECT_PATH, "release/2.x", stamp=True,
        )

    async def test_checkpoint_from_before_branches_counts_as_default_branch(self) -> None:
        _c, repos = _routed(None, ("old-sha", _PROJECT_PATH, None))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_incremental.assert_awaited_once()
        repos._sync_repo_full.assert_not_awaited()

    async def test_old_checkpoint_with_a_chosen_branch_syncs_the_difference(self) -> None:
        _c, repos = _routed(_branch_filters(["release/2.x"]), ("old-sha", _PROJECT_PATH, None))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_incremental.assert_awaited_once()
        repos._sync_repo_full.assert_not_awaited()

    async def test_missing_branch_is_a_sync_problem_and_keeps_records(self) -> None:
        c, repos = _routed(_branch_filters(["gone"]), ("old-sha", _PROJECT_PATH, "gone"))
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(
            success=False, data=None, error="404 Branch Not Found", status_code=404,
        ))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_not_awaited()
        [problem] = [call.args[0] for call in c.note_sync_problem.call_args_list]
        assert "'gone'" in problem and "does not exist" in problem
        c.note_failed_read.assert_not_called()
        repos._keep_stored_code.assert_not_awaited()

    async def test_empty_repository_with_no_default_branch_is_not_read(self) -> None:
        c, repos = _routed(None, (None, None, None))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, None)

        c.runtime.ds_call.assert_not_awaited()
        c.note_failed_read.assert_not_called()
        c.note_sync_problem.assert_not_called()
        repos._keep_stored_code.assert_not_awaited()
        repos._sync_repo_full.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_not_awaited()

    async def test_missing_default_branch_keeps_the_stored_code(self) -> None:
        c, repos = _routed(None, ("old-sha", _PROJECT_PATH, "main"))
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(
            success=False, data=None, error="404 Branch Not Found", status_code=404,
        ))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._keep_stored_code.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH)
        c.note_failed_read.assert_not_called()
        c.note_sync_problem.assert_not_called()
        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_not_awaited()

    async def test_branch_without_head_commit_keeps_the_stored_code(self) -> None:
        c, repos = _routed(None, ("old-sha", _PROJECT_PATH, "main"))
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(
            success=True, data={"name": "main", "commit": None}, error=None, status_code=200,
        ))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._keep_stored_code.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH)
        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_not_awaited()

    @pytest.mark.parametrize("status", [403, 500])
    async def test_other_failed_branch_reads_keep_nothing(self, status: int) -> None:
        # 403 is an answer (an ACL the sync cannot read opens no access); 5xx notes a problem.
        c, repos = _routed(None, ("old-sha", _PROJECT_PATH, "main"))
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(
            success=False, data=None, error=str(status), status_code=status,
        ))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        c.note_failed_read.assert_called_once()
        repos._keep_stored_code.assert_not_awaited()
        repos._sync_repo_full.assert_not_awaited()


class TestWalkAtCommit:
    async def test_entries_are_keyed_as_head_and_linked_to_the_branch(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _branch_filters(["release/2.x"])
        c.runtime.ds_call_async = AsyncMock(return_value=_page(
            [{"name": "src", "path": "src", "sha": "t1", "type": "tree",
              "webPath": "/ns/proj/-/tree/head-sha/src",
              "webUrl": "https://gitlab.com/ns/proj/-/tree/head-sha/src"}],
            [{"name": "a.py", "path": "src/a.py", "sha": "b1", "type": "blob",
              "webPath": "/ns/proj/-/blob/head-sha/src/a.py",
              "webUrl": "https://gitlab.com/ns/proj/-/blob/head-sha/src/a.py"}],
        ))

        kind, trees, blobs, _info, _err = await ReposSync(c)._fetch_entries_page_once(
            _PROJECT_PATH, _PROJECT_ID, "", "head-sha",
        )

        assert kind == "data"
        assert c.runtime.ds_call_async.await_args.kwargs["ref"] == "head-sha"
        assert trees[0]["webPath"] == "/ns/proj/-/tree/HEAD/src"
        assert trees[0]["webUrl"] == "https://gitlab.com/ns/proj/-/tree/release/2.x/src"
        assert blobs[0]["webPath"] == "/ns/proj/-/blob/HEAD/src/a.py"
        # A file stays pinned to the commit it was read at.
        assert blobs[0]["webUrl"] == "https://gitlab.com/ns/proj/-/blob/head-sha/src/a.py"

    async def test_unexpected_web_path_is_rebuilt_from_the_path(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call_async = AsyncMock(return_value=_page([], [
            {"name": "a.py", "path": "src/a.py", "sha": "b1", "type": "blob",
             "webPath": "/ns/proj/-/blob/main/src/a.py", "webUrl": "https://gitlab.com/x"},
        ]))

        _kind, _trees, blobs, *_ = await ReposSync(c)._fetch_entries_page_once(
            _PROJECT_PATH, _PROJECT_ID, "", "head-sha",
        )

        assert blobs[0]["webPath"] == "/ns/proj/-/blob/HEAD/src/a.py"

    async def test_a_head_walk_keeps_gitlab_s_folder_link(self) -> None:
        c = make_mock_connector()
        tree = {"name": "src", "path": "src", "sha": "t1", "type": "tree",
                "webPath": "/ns/proj/-/tree/HEAD/src", "webUrl": "https://gitlab.com/ns/proj/-/tree/HEAD/src"}
        c.runtime.ds_call_async = AsyncMock(return_value=_page([tree], []))

        _kind, trees, *_ = await ReposSync(c)._fetch_entries_page_once(_PROJECT_PATH, _PROJECT_ID, "")

        assert c.runtime.ds_call_async.await_args.kwargs["ref"] == "HEAD"
        assert trees == [{**tree, "movedFrom": None}]

    async def test_files_walked_at_a_commit_are_pinned_to_it(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call_async = AsyncMock(return_value=_page([], [
            {"name": "a.py", "path": "a.py", "sha": "b1", "type": "blob",
             "webPath": "/ns/proj/-/blob/head-sha/a.py", "webUrl": "https://gitlab.com/x"},
        ]))
        repos = ReposSync(c)
        repos.build_code_file_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        assert await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH, "head-sha") is WalkOutcome.COMPLETE

        assert repos.build_code_file_records.await_args.kwargs["commit_sha"] == "head-sha"
        repos._remove_unwalked.assert_awaited_once_with(_PROJECT_ID, {"/ns/proj/-/blob/HEAD/a.py"})

    async def test_files_walked_at_head_are_not_pinned(self) -> None:
        c = make_mock_connector()
        c.runtime.ds_call_async = AsyncMock(return_value=_page([], [
            {"name": "a.py", "path": "a.py", "sha": "b1", "type": "blob",
             "webPath": "/ns/proj/-/blob/HEAD/a.py", "webUrl": "https://gitlab.com/x"},
        ]))
        repos = ReposSync(c)
        repos.build_code_file_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)

        await repos._sync_repo_full(_PROJECT_ID, _PROJECT_PATH)

        assert repos.build_code_file_records.await_args.kwargs["commit_sha"] is None


class TestIncrementalFoldersAndDates:
    async def test_new_folder_links_to_the_chosen_branch(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _branch_filters(["release/2.x"])
        repos = ReposSync(c)
        repos._process_records = AsyncMock(return_value=True)

        await repos._ensure_folder_records_for_paths(_PROJECT_ID, _PROJECT_PATH, ["src/a.py"], ref="new-sha")

        [update] = repos._process_records.await_args.args[0]
        assert update.record.external_record_id == "/ns/proj/-/tree/HEAD/src"
        assert update.record.weburl == "https://gitlab.com/ns/proj/-/tree/release/2.x/src"

    async def test_new_folder_on_the_default_branch_links_head(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._process_records = AsyncMock(return_value=True)

        await repos._ensure_folder_records_for_paths(_PROJECT_ID, _PROJECT_PATH, ["src/a.py"], ref="new-sha")

        [update] = repos._process_records.await_args.args[0]
        assert update.record.weburl == "https://gitlab.com/ns/proj/-/tree/HEAD/src"

    async def test_dates_come_from_the_chosen_branch(self) -> None:
        c = make_mock_connector()
        c.sync_filters = _branch_filters(["release/2.x"])
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data={
            "oldest_committed_date": "2024-01-01T00:00:00Z", "newest_committed_date": "2024-01-05T00:00:00Z",
        }))

        await ReposSync(c)._fetch_code_file_timestamps_batch(_PROJECT_ID, ["src/a.py"])

        assert c.runtime.ds_call.await_args.kwargs["ref_name"] == "release/2.x"


class TestExcludeMeaning:
    """Saved Exclude entries a newer matcher reads differently owe one walk, which removes what they now exclude."""

    @staticmethod
    def _excludes(*values: str) -> FilterCollection:
        return FilterCollection.model_validate({"filters": [{
            "key": SyncFilterKey.EXCLUDE_PATHS.value, "type": "list", "operator": "in", "value": list(values),
        }]})

    async def test_a_checkpoint_from_before_the_new_reading_is_walked_in_full_even_at_the_same_commit(self) -> None:
        c, repos = _routed(self._excludes("web_tests"), ("head-sha", _PROJECT_PATH, "main"))
        repos._get_exclude_meaning = AsyncMock(return_value=None)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_awaited_once()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_awaited_once_with(_PROJECT_ID, "head-sha", _PROJECT_PATH, "main", stamp=True)

    async def test_a_project_synced_under_this_reading_is_left_alone(self) -> None:
        _c, repos = _routed(self._excludes("web_tests"), ("head-sha", _PROJECT_PATH, "main"))
        repos._get_exclude_meaning = AsyncMock(return_value=EXCLUDE_MEANING_VERSION)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()

    async def test_a_project_with_no_exclude_entries_is_not_walked_for_it(self) -> None:
        _c, repos = _routed(None, ("head-sha", _PROJECT_PATH, "main"))
        repos._get_exclude_meaning = AsyncMock(return_value=None)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_not_awaited()

    async def test_the_version_is_read_back_from_the_checkpoint(self) -> None:
        c = make_mock_connector()
        c.record_sync_point.read_sync_point = AsyncMock(return_value={"last_commit_sha": "abc", "exclude_meaning": EXCLUDE_MEANING_VERSION})
        assert await ReposSync(c)._get_exclude_meaning(_PROJECT_ID) == EXCLUDE_MEANING_VERSION
        c.record_sync_point.read_sync_point = AsyncMock(return_value={"last_commit_sha": "abc"})
        assert await ReposSync(c)._get_exclude_meaning(_PROJECT_ID) is None


class TestCheckpoint:
    async def test_branch_is_read_back(self) -> None:
        c = make_mock_connector()
        c.record_sync_point.read_sync_point = AsyncMock(return_value={
            "last_commit_sha": "abc", "project_path": _PROJECT_PATH, "branch": "release/2.x",
        })

        assert await ReposSync(c)._get_code_repo_checkpoint(_PROJECT_ID) == ("abc", _PROJECT_PATH, "release/2.x")


class TestListBranches:
    def test_search_is_sent_only_when_given(self) -> None:
        ds = GitLabDataSource.__new__(GitLabDataSource)
        project = MagicMock()
        ds._project = MagicMock(return_value=project)

        ds.list_branches("ns/proj", page=2, per_page=10)
        ds.list_branches("ns/proj", search="rel")

        assert project.branches.list.call_args_list[0].kwargs == {"page": 2, "per_page": 10, "get_all": False}
        assert project.branches.list.call_args_list[1].kwargs == {
            "page": 1, "per_page": 20, "get_all": False, "search": "rel",
        }

    def test_failure_carries_the_status(self) -> None:
        ds = GitLabDataSource.__new__(GitLabDataSource)
        error = Exception("404 Project Not Found")
        error.response_code = 404
        ds._project = MagicMock(side_effect=error)

        res = ds.list_branches("ns/gone")

        assert res.success is False
        assert res.status_code == 404


class TestBranchPicker:
    def _connector(self, rows: list, project_default: str | None = None) -> MagicMock:
        c = make_mock_connector()
        c.runtime.refresh_token_if_needed = AsyncMock()
        c._request_filter_context_group_paths = ["ns/proj"]

        async def ds_call(method, *args, **kwargs) -> object:
            if method is c.data_source.list_branches:
                return MagicMock(success=True, data=rows)
            return MagicMock(success=True, data=SimpleNamespace(default_branch=project_default))

        c.runtime.ds_call = AsyncMock(side_effect=ds_call)
        return c

    async def test_no_project_in_the_form_lists_nothing(self) -> None:
        c = make_mock_connector()
        c.runtime.refresh_token_if_needed = AsyncMock()
        c._request_filter_context_group_paths = []

        resp = await FiltersHelper(c).get_filter_options(SyncFilterKey.BRANCH.value)

        assert resp.options == []
        assert resp.message == "Select a repository to list its branches."

    async def test_default_branch_on_the_page_leads(self) -> None:
        c = self._connector([
            SimpleNamespace(name="dev", default=False), SimpleNamespace(name="main", default=True),
        ])

        resp = await FiltersHelper(c).get_filter_options(SyncFilterKey.BRANCH.value, limit=2)

        assert [(o.id, o.label) for o in resp.options] == [("main", "main (default)"), ("dev", "dev")]
        assert resp.has_more is True
        list_call = c.runtime.ds_call.await_args_list[0]
        assert list_call.args[1:] == ("ns/proj",)
        assert list_call.kwargs == {"search": None, "page": 1, "per_page": 2}

    async def test_default_branch_off_the_page_is_looked_up_for_page_one(self) -> None:
        c = self._connector([SimpleNamespace(name="dev", default=False)], project_default="trunk")

        resp = await FiltersHelper(c).get_filter_options(SyncFilterKey.BRANCH.value)

        assert [o.id for o in resp.options] == ["trunk", "dev"]
        assert resp.has_more is False

    async def test_later_pages_do_not_repeat_the_default_branch(self) -> None:
        c = self._connector([
            SimpleNamespace(name="main", default=True), SimpleNamespace(name="zeta", default=False),
        ])

        resp = await FiltersHelper(c).get_filter_options(SyncFilterKey.BRANCH.value, page=2)

        assert [o.id for o in resp.options] == ["zeta"]

    async def test_search_leaves_out_a_default_branch_that_does_not_match(self) -> None:
        c = self._connector([SimpleNamespace(name="release/2.x", default=False)], project_default="main")

        resp = await FiltersHelper(c).get_filter_options(SyncFilterKey.BRANCH.value, search="rel")

        assert [o.id for o in resp.options] == ["release/2.x"]
        assert c.runtime.ds_call.await_args_list[0].kwargs["search"] == "rel"

    async def test_pattern_search_keeps_the_default_branch_gitlab_matched(self) -> None:
        # GitLab reads ^, $ and * as a pattern, so "^ma" matches main although the
        # text "^ma" is not in it: what GitLab returned decides, not a substring test.
        c = self._connector([SimpleNamespace(name="main", default=True), SimpleNamespace(name="maint", default=False)])

        resp = await FiltersHelper(c).get_filter_options(SyncFilterKey.BRANCH.value, search="^ma")

        assert [(o.id, o.label) for o in resp.options] == [("main", "main (default)"), ("maint", "maint")]

    async def test_search_keeps_gitlab_order_and_a_default_branch_on_a_later_page(self) -> None:
        # A search does not move the default branch to page 1, so a later page must
        # not drop it either: each match is listed once, where GitLab put it.
        c = self._connector([SimpleNamespace(name="main", default=True), SimpleNamespace(name="mainline", default=False)])

        resp = await FiltersHelper(c).get_filter_options(SyncFilterKey.BRANCH.value, page=2, search="main")

        assert [o.id for o in resp.options] == ["main", "mainline"]
        assert all(call.args[0] != c.data_source.get_project for call in c.runtime.ds_call.await_args_list)


class TestUncompilableExcludeEntry:
    """An Exclude Paths entry that cannot be compiled stops the project before any read or write (R3-8)."""

    async def test_nothing_is_walked_and_the_stored_code_is_kept(self) -> None:
        c, repos = _routed(None, (None, None, None))
        c.sync_filters = FilterCollection.model_validate({"filters": [{
            "key": SyncFilterKey.EXCLUDE_PATHS.value, "type": "list", "operator": "in", "value": ["[z-a]/x"],
        }]})
        c.note_sync_problem = MagicMock()

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        c.runtime.ds_call.assert_not_awaited()  # no branch lookup either: nothing is read before the entry is fixed
        repos._load_linguist_exclusions.assert_not_awaited()
        repos._get_code_repo_checkpoint.assert_not_awaited()
        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_not_awaited()
        repos._keep_stored_code.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH)
        assert "[z-a]/x" in c.note_sync_problem.call_args.args[0]


class TestCodeIdStamp:
    """The checkpoint write carries the id stamp only when it was earned (valid already, nothing encoded
    stored, or a walk completed), so a failed id walk is never stamped by the run after it."""

    @staticmethod
    def _site(site: str) -> tuple[MagicMock, ReposSync]:
        if site == "branch_changed":
            c, repos = _routed(_branch_filters(["release/2.x"]), ("head-sha", _PROJECT_PATH, "main"))
        else:
            c, repos = _routed(None, ("old-sha", _PROJECT_PATH, "main"))
        repos._sync_repo_incremental = AsyncMock(return_value=site != "fallback_walk")
        return c, repos

    @pytest.mark.parametrize("site", ["incremental", "fallback_walk", "branch_changed"])
    @pytest.mark.parametrize("state", ["valid", "nothing_encoded", "encoded_not_due"])
    async def test_the_stamp_is_written_only_when_earned(self, site: str, state: str) -> None:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        _c, repos = self._site(site)
        last_sha = "head-sha" if site == "branch_changed" else "old-sha"
        extras = {
            "valid": {"idScheme": f"2:{last_sha}:{_PROJECT_PATH}"},
            "nothing_encoded": {},
            "encoded_not_due": {"idSchemeEncoded": True, "idSchemeTriedAt": get_epoch_timestamp_in_ms()},
        }[state]
        repos._get_code_sync_point = AsyncMock(return_value=extras)
        repos._stored_code_has_encoded_ids = AsyncMock(return_value=state != "nothing_encoded")

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        # A walk that completed earns the stamp whatever came before it.
        earned = state != "encoded_not_due" or site == "fallback_walk"
        assert repos._update_code_repo_checkpoint.await_args.kwargs["stamp"] is earned
        if state == "encoded_not_due":
            repos._stored_code_has_encoded_ids.assert_not_awaited()  # the marker spares the scan
        if site != "fallback_walk":
            repos._sync_repo_full.assert_not_awaited()

    async def test_the_attempt_time_is_written_before_the_walk(self) -> None:
        import asyncio

        c, repos = _routed(None, ("old-sha", _PROJECT_PATH, "main"))
        repos._stored_code_has_encoded_ids = AsyncMock(return_value=True)
        repos._sync_repo_full = AsyncMock(side_effect=asyncio.CancelledError)

        with pytest.raises(asyncio.CancelledError):
            await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        [(_key, written)] = [call.args for call in c.record_sync_point.update_sync_point.await_args_list]
        assert written["idSchemeEncoded"] is True
        assert isinstance(written["idSchemeTriedAt"], int)

        # The restart finds the attempt: no second walk inside the day, and no scan.
        repos._get_code_sync_point = AsyncMock(return_value=written)
        repos._sync_repo_full.reset_mock()
        repos._stored_code_has_encoded_ids.reset_mock()
        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_not_awaited()
        repos._stored_code_has_encoded_ids.assert_not_awaited()
        assert repos._update_code_repo_checkpoint.await_args.kwargs["stamp"] is False

    @pytest.mark.parametrize("walk", ["fails", "raises"])
    async def test_a_failed_forced_walk_is_not_followed_by_a_full_walk(self, walk: str) -> None:
        c, repos = _routed(None, ("old-sha", _PROJECT_PATH, "main"))
        repos._stored_code_has_encoded_ids = AsyncMock(return_value=True)
        repos._sync_repo_full = AsyncMock(
            return_value=WalkOutcome.FAILED, side_effect=RuntimeError("graph down") if walk == "raises" else None,
        )
        repos._sync_repo_incremental = AsyncMock(return_value=False)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_awaited_once()  # the id walk only, no fallback walk
        repos._sync_repo_incremental.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH, "old-sha", "head-sha")
        repos._update_code_repo_checkpoint.assert_not_awaited()
        c.note_sync_problem.assert_called_once_with(f"code of project {_PROJECT_PATH}: changes since old-sha are pending")

    async def test_a_completed_forced_walk_stamps_and_ends_the_run(self) -> None:
        _c, repos = _routed(None, ("old-sha", _PROJECT_PATH, "main"))
        repos._stored_code_has_encoded_ids = AsyncMock(return_value=True)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH, "head-sha")
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_awaited_once_with(
            _PROJECT_ID, "head-sha", _PROJECT_PATH, "main", stamp=True,
        )
