"""Pinned revisions and Include paths of the GitLab code sync (GitHub's feature, ported to GitLab projects).

A project pinned to a tag or a commit syncs that revision, a moved pin syncs the difference, a pin that cannot be applied leaves
every record and the checkpoint as they are (and the run incomplete), and Include paths narrow what is synced on top of Exclude Paths and the built-in rules.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.gitlab.pins import PinError, Target
from app.connectors.sources.gitlab.repos import ReposSync, WalkOutcome

from .conftest import branch_res, make_mock_connector

pytestmark = pytest.mark.anyio

_ID = 42
_PATH = "grp/sub/proj"
_SHA_A = "a" * 40
_SHA_B = "b" * 40


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _filters(*, pin: str | None = None, include: list[str] | None = None, exclude: list[str] | None = None) -> FilterCollection:
    rows = []
    if pin is not None:
        rows.append({"key": SyncFilterKey.PINNED_REVISIONS.value, "type": "list", "operator": "in", "value": [pin]})
    if include is not None:
        rows.append({"key": SyncFilterKey.INCLUDE_PATHS.value, "type": "list", "operator": "in", "value": include})
    if exclude is not None:
        rows.append({"key": SyncFilterKey.EXCLUDE_PATHS.value, "type": "list", "operator": "in", "value": exclude})
    return FilterCollection.model_validate({"filters": rows})


def _routed(sync_filters: FilterCollection | None, checkpoint: tuple, *, target: Target | PinError | None = None,
            point: dict | None = None) -> tuple[MagicMock, ReposSync]:
    c = make_mock_connector()
    c.sync_filters = sync_filters
    c.runtime.ds_call = AsyncMock(return_value=branch_res("branch-head"))
    c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
    c.record_sync_point.delete_sync_point = AsyncMock()
    c.record_sync_point.update_sync_point = AsyncMock()
    repos = ReposSync(c)
    repos._load_linguist_exclusions = AsyncMock(return_value=None)
    repos._get_code_repo_checkpoint = AsyncMock(return_value=checkpoint)
    repos._get_code_sync_point = AsyncMock(return_value=point or {})
    repos._update_code_repo_checkpoint = AsyncMock()
    repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.COMPLETE)
    repos._sync_repo_incremental = AsyncMock(return_value=True)
    repos._keep_stored_code = AsyncMock()
    repos._mark_applying = AsyncMock(return_value=True)
    if isinstance(target, PinError):
        repos.pins.resolve = AsyncMock(side_effect=target)
    elif target is not None:
        repos.pins.resolve = AsyncMock(return_value=target)
    return c, repos


class TestPinnedRun:
    async def test_a_first_sync_walks_the_pinned_commit_and_never_asks_for_the_branch(self) -> None:
        c, repos = _routed(_filters(pin=f"{_PATH}#{_ID}@v1"), (None, None, None), target=Target("pin:v1", _SHA_A, pinned=True))

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_awaited_once_with(_ID, _PATH, _SHA_A)
        repos._update_code_repo_checkpoint.assert_awaited_once_with(_ID, _SHA_A, _PATH, "pin:v1", stamp=True)
        assert not [call for call in c.runtime.ds_call.await_args_list if call.args and call.args[0] is c.data_source.get_branch]

    async def test_moving_the_pin_syncs_the_difference_not_the_whole_tree(self) -> None:
        _c, repos = _routed(_filters(pin=f"{_PATH}#{_ID}@v2"), (_SHA_A, _PATH, "pin:v1"), target=Target("pin:v2", _SHA_B, pinned=True))

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_incremental.assert_awaited_once_with(_ID, _PATH, _SHA_A, _SHA_B)
        repos._sync_repo_full.assert_not_awaited()
        repos._mark_applying.assert_awaited_once_with(_ID)  # records of two commits sit behind one checkpoint until it ends
        repos._update_code_repo_checkpoint.assert_awaited_once_with(_ID, _SHA_B, _PATH, "pin:v2", stamp=True)

    async def test_the_same_pin_at_the_same_commit_does_nothing(self) -> None:
        _c, repos = _routed(_filters(pin=f"{_PATH}#{_ID}@v1"), (_SHA_A, _PATH, "pin:v1"), target=Target("pin:v1", _SHA_A, pinned=True))

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._mark_applying.assert_not_awaited()

    async def test_removing_the_pin_returns_to_the_branch_by_difference(self) -> None:
        _c, repos = _routed(None, (_SHA_A, _PATH, "pin:v1"))

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_incremental.assert_awaited_once_with(_ID, _PATH, _SHA_A, "branch-head")
        repos._update_code_repo_checkpoint.assert_awaited_once_with(_ID, "branch-head", _PATH, "main", stamp=True)

    async def test_a_pin_that_cannot_be_applied_changes_nothing_and_the_run_is_incomplete(self) -> None:
        """T3: the pinned tag was deleted in GitLab. Nothing is listed, written or pruned, the checkpoint stays, the records are kept and
        the problem is noted (the run ends incomplete)."""
        c, repos = _routed(_filters(pin=f"{_PATH}#{_ID}@v1"), (_SHA_A, _PATH, "pin:v1"), target=PinError("grp/sub/proj has no tag 'v1'."))

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_not_awaited()
        repos._keep_stored_code.assert_awaited_once_with(_ID, _PATH)
        [problem] = [call.args[0] for call in c.note_sync_problem.call_args_list]
        assert "no tag 'v1'" in problem and "existing records kept" in problem
        c.record_sync_point.delete_sync_point.assert_awaited()  # the containment proof of an earlier run is not one any more
        assert not [call for call in c.runtime.ds_call.await_args_list if call.args and call.args[0] is c.data_source.get_branch]

    async def test_a_pin_is_per_project(self) -> None:
        """Another project's entry (by id) never pins this one."""
        c, repos = _routed(_filters(pin="other/proj#7@v1"), (None, None, None))

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_awaited_once_with(_ID, _PATH, "branch-head")
        repos._update_code_repo_checkpoint.assert_awaited_once_with(_ID, "branch-head", _PATH, "main", stamp=True)

    async def test_a_stored_entry_that_cannot_be_read_stops_its_project_not_the_others(self) -> None:
        c, repos = _routed(_filters(pin=f"{_PATH}#{_ID}@"), (_SHA_A, _PATH, "main"))

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._keep_stored_code.assert_awaited_once_with(_ID, _PATH)
        assert "cannot be read" in c.note_sync_problem.call_args.args[0]


class TestIncludePaths:
    async def test_a_moved_pin_under_include_is_one_guarded_listing_not_an_unguarded_delete(self) -> None:
        """A commit without the included path would have its records deleted by a difference sync; a full listing refuses that."""
        _c, repos = _routed(
            _filters(pin=f"{_PATH}#{_ID}@v2", include=[f"{_PATH}#{_ID}:src/"]), (_SHA_A, _PATH, "pin:v1"),
            target=Target("pin:v2", _SHA_B, pinned=True), point={"included": ["src/"]},
        )

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_incremental.assert_not_awaited()
        repos._sync_repo_full.assert_awaited_once_with(_ID, _PATH, _SHA_B)
        repos._mark_applying.assert_awaited_once_with(_ID)

    async def test_include_entries_that_vanished_do_not_widen_the_project(self) -> None:
        c, repos = _routed(None, (_SHA_A, _PATH, "main"), point={"included": ["src/"]})

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_not_awaited()
        repos._update_code_repo_checkpoint.assert_not_awaited()
        repos._keep_stored_code.assert_awaited_once_with(_ID, _PATH)
        assert "Re-save the filters" in c.note_sync_problem.call_args.args[0]

    async def test_an_interrupted_difference_sync_is_followed_by_a_full_listing(self) -> None:
        _c, repos = _routed(None, (_SHA_A, _PATH, "main"), point={"applying": True})

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_awaited_once_with(_ID, _PATH, "branch-head")
        repos._sync_repo_incremental.assert_not_awaited()

    async def test_include_and_exclude_both_apply_and_the_built_in_rules_still_do(self) -> None:
        """T2: a path is synced when an Include selects it, no Exclude covers it and the built-in rules keep it."""
        seen: dict[str, bool] = {}
        c, repos = _routed(
            _filters(include=[f"{_PATH}#{_ID}:src/", f"{_PATH}#{_ID}:docs/*.md"], exclude=["src/generated/**", "docs/private.md"]),
            (None, None, None),
        )

        async def judge(*_args: object, **_kw: object) -> WalkOutcome:
            for path in ("src/app.py", "src/generated/x.py", "docs/guide.md", "docs/private.md", "lib/other.py",
                         "src/node_modules/p.js", "README.md"):
                seen[path] = repos._policy.keeps_file(path)
            return WalkOutcome.COMPLETE

        repos._sync_repo_full = AsyncMock(side_effect=judge)

        await repos.run(_ID, _PATH, "main")

        assert seen == {
            "src/app.py": True, "src/generated/x.py": False,  # Exclude beats Include
            "docs/guide.md": True, "docs/private.md": False,  # a second Include entry adds up; Exclude beats it too
            "lib/other.py": False, "README.md": False,  # outside every Include
            "src/node_modules/p.js": False,  # the built-in rules still apply inside an included path
        }
        assert repos._policy.include_specs == ("src/", "docs/*.md")

    async def test_the_checkpoint_remembers_the_include_entries(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        repos._run_include = ("src/", "docs/")

        await repos._update_code_repo_checkpoint(_ID, _SHA_A, _PATH, "main")

        _key, data = c.record_sync_point.update_sync_point.call_args_list[0].args
        assert data["included"] == ["src/", "docs/"] and data["applying"] is False

    async def test_include_that_selects_nothing_in_an_api_walk_prunes_nothing(self) -> None:
        c, repos = _routed(_filters(include=[f"{_PATH}#{_ID}:typo/"]), (None, None, None))
        repos = ReposSync(c)
        repos._policy = ReposSync(c)._policy.__class__(include_specs=("typo/",))
        blob = {"name": "a.py", "path": "src/a.py", "sha": "s", "webPath": f"/{_PATH}/-/blob/HEAD/src/a.py", "webUrl": "u"}
        repos._fetch_entries_page = AsyncMock(return_value=("data", [], [blob], {"hasNextPage": False, "endCursor": ""}))
        repos.build_code_file_records = AsyncMock(return_value=True)
        repos._remove_unwalked = AsyncMock(return_value=True)
        repos._keep_stored_code = AsyncMock()

        outcome = await repos._sync_repo_full(_ID, _PATH, _SHA_A)

        assert outcome is WalkOutcome.FAILED_NOTED
        repos._remove_unwalked.assert_not_awaited()
        repos._keep_stored_code.assert_awaited_once_with(_ID, _PATH)
        assert "Include path 'typo/' selects no file" in c.note_sync_problem.call_args.args[0]


class TestOldCheckpoints:
    async def test_a_checkpoint_saved_before_pins_and_includes_existed_is_a_plain_difference_sync(self) -> None:
        c, repos = _routed(None, ("old-head", _PATH, "main"), point={"last_commit_sha": "old-head", "project_path": _PATH, "branch": "main"})

        await repos.run(_ID, _PATH, "main")

        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_awaited_once()
        repos._mark_applying.assert_not_awaited()
        c.note_sync_problem.assert_not_called()


class TestRefs:
    async def test_links_of_a_pinned_project_name_its_revision_and_other_projects_are_unaffected(self) -> None:
        c, repos = _routed(_filters(pin=f"{_PATH}#{_ID}@v1"), (None, None, None), target=Target("pin:v1", _SHA_A, pinned=True))
        await repos.run(_ID, _PATH, "main")
        assert repos._link_ref() == "v1"

        repos.pins.resolve = AsyncMock()
        await repos.run(99, "other/proj", "main")
        assert repos._link_ref() == "HEAD"

    async def test_dates_are_read_at_the_pinned_commit_or_not_at_all(self) -> None:
        c, repos = _routed(_filters(pin=f"{_PATH}#{_ID}@v1"), (None, None, None), target=Target("pin:v1", _SHA_A, pinned=True))
        await repos.run(_ID, _PATH, "main")
        assert repos.ref_for_reads(_ID, _PATH) == _SHA_A

        _c2, refused = _routed(_filters(pin=f"{_PATH}#{_ID}@v1"), (None, None, None), target=PinError("gone"))
        await refused.run(_ID, _PATH, "main")
        assert refused.ref_for_reads(_ID, _PATH) is None  # never the moving branch
        assert await refused._fetch_code_file_timestamps_batch(_ID, ["a.py"]) == {}

    async def test_an_unpinned_project_reads_dates_from_its_branch(self) -> None:
        _c, repos = _routed(None, (None, None, None))
        await repos.run(_ID, _PATH, "main")
        assert repos.ref_for_reads(_ID, _PATH) == "HEAD"


class TestSyncTimeFiltersUnderInclude:
    async def test_a_file_the_indexer_refuses_is_still_recorded_with_its_refusal_inside_an_included_path(self) -> None:
        """Include decides which files are synced; the type decision made at sync time is made on those, unchanged."""
        from app.connectors.sources.gitlab.repos import sync_time_refusal  # noqa: F401 - the decision the record builder takes

        c = make_mock_connector()
        repos = ReposSync(c)
        repos._policy = repos._policy.__class__(include_specs=("data/",))
        repos._process_records = AsyncMock()
        wp = f"/{_PATH}/-/blob/HEAD/data/x.asn"
        node = {"path": "data/x.asn", "name": "x.asn", "sha": "s1", "webPath": wp, "webUrl": f"https://gitlab.com{wp}"}
        outside = {"path": "lib/y.asn", "name": "y.asn", "sha": "s2", "webPath": wp.replace("data/x", "lib/y"), "webUrl": "u"}

        await repos.build_code_file_records([node, outside], _ID, _PATH)

        [update] = repos._process_records.call_args.args[0]  # only the included one is written
        assert update.record.indexing_status == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
