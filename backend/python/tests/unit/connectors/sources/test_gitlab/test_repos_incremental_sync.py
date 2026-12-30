"""Comprehensive unit tests for gitlab incremental-sync functionality.

Ports all scenarios from the legacy test_gitlab_incremental_sync.py to the
refactored gitlab module structure where:
- ``_classify_compare_diffs`` is a module-level function (no self)
- incremental sync methods live on ``ReposSync(connector)``

Covers:
* File operations: content change, rename, move, delete, add, dotfile filtering
* Directory operations: rename/move inferred from file-level diffs, cascade delete
* SHA reconciliation: identical-content move detected without renamed_file flag
* Diff-API failure and history-rewrite → full-sync fallback
* Reindex event emission: modify fires on_new_records, rename fires on_records_moved
* Routing: no checkpoint → full sync, head unchanged → no-op, fallback on failure

Async test execution:
    - In CI (pytest-asyncio installed, asyncio_mode=auto in pytest.ini): tests are
      discovered automatically as asyncio tests without any decorator needed.
    - Locally (anyio installed): module-level pytestmark = pytest.mark.anyio ensures
      async tests are run via the anyio pytest plugin on the asyncio backend.
"""
from __future__ import annotations

import base64
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.gitlab.constants import GITLAB_COMPARE_DIFF_LIMIT
from app.connectors.sources.gitlab.repos import (
    ReposSync,
    WalkOutcome,
    _classify_compare_diffs,
)
from app.modules.parsers.code_parser.path_policy import BUILTIN_RULES_VERSION

from .conftest import (
    branch_res,
    diff_entry,
    fail_compare,
    make_mock_connector,
    ok_compare,
    paged_res,
    tree_entry,
)

pytestmark = pytest.mark.anyio

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_PROJECT_ID = 42
_PROJECT_PATH = "my-group/my-project"
_FROM_SHA = "oldsha01"
_TO_SHA = "newsha99"

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


# ---------------------------------------------------------------------------
# Object-attribute shaped diff (covers getattr branch in _classify_compare_diffs)
# ---------------------------------------------------------------------------

class _AttrDiff:
    def __init__(
        self,
        old_path: str,
        new_path: str,
        deleted_file: bool = False,
        renamed_file: bool = False,
        new_file: bool = False,
    ) -> None:
        self.old_path = old_path
        self.new_path = new_path
        self.deleted_file = deleted_file
        self.renamed_file = renamed_file
        self.new_file = new_file


def _make_incremental_connector() -> tuple[MagicMock, ReposSync]:
    """Build a connector mock + ReposSync with internal helpers pre-stubbed."""
    c = make_mock_connector()
    repos = ReposSync(c)
    repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))
    repos._delete_code_files_by_paths = AsyncMock()
    repos._apply_code_renames = AsyncMock(return_value=True)
    repos._upsert_code_files_by_paths = AsyncMock(return_value=True)
    repos._cleanup_emptied_folders = AsyncMock()
    repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.COMPLETE)
    repos._get_code_repo_checkpoint = AsyncMock(return_value=(None, None, None))
    repos._update_code_repo_checkpoint = AsyncMock()
    repos.build_code_file_records = AsyncMock()
    return c, repos


# ===========================================================================
# 1. TestClassifyCompareDiffs — module-level function
# ===========================================================================


class TestClassifyCompareDiffs:
    """Pure unit tests for _classify_compare_diffs (module-level function)."""

    # --- Single-operation cases ---

    def test_plain_modify(self) -> None:
        diffs = [diff_entry(old_path="src/a.py", new_path="src/a.py")]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert deletes == []
        assert adds == []
        assert modifies == ["src/a.py"]
        assert renames == []

    def test_new_file_add(self) -> None:
        diffs = [diff_entry(old_path="src/new.py", new_path="src/new.py", new_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert adds == ["src/new.py"]
        assert deletes == [] and modifies == [] and renames == []

    def test_delete(self) -> None:
        diffs = [diff_entry(old_path="src/gone.py", new_path="src/gone.py", deleted_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert deletes == ["src/gone.py"]
        assert adds == [] and modifies == [] and renames == []

    def test_rename_same_directory(self) -> None:
        diffs = [diff_entry(old_path="src/old.py", new_path="src/new.py", renamed_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert renames == [("src/old.py", "src/new.py")]
        assert deletes == [] and adds == [] and modifies == []

    def test_move_across_directories(self) -> None:
        diffs = [diff_entry(old_path="lib/utils.py", new_path="src/utils.py", renamed_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert renames == [("lib/utils.py", "src/utils.py")]
        assert deletes == [] and adds == [] and modifies == []

    # --- Dotfile normalization rules ---

    def test_rename_to_dotfile_target_degrades_to_delete(self) -> None:
        diffs = [diff_entry(old_path="src/readme.md", new_path="src/.readme.md", renamed_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert deletes == ["src/readme.md"]
        assert adds == [] and modifies == [] and renames == []

    def test_rename_from_dotfile_source_degrades_to_add(self) -> None:
        diffs = [diff_entry(old_path="src/.hidden.py", new_path="src/visible.py", renamed_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert adds == ["src/visible.py"]
        assert deletes == [] and modifies == [] and renames == []

    def test_plain_dotfile_add_dropped(self) -> None:
        diffs = [diff_entry(old_path=".env", new_path=".env", new_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert adds == [] and deletes == [] and modifies == [] and renames == []

    def test_plain_dotfile_modify_dropped(self) -> None:
        diffs = [diff_entry(old_path=".gitignore", new_path=".gitignore")]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert modifies == [] and adds == [] and deletes == [] and renames == []

    def test_plain_dotfile_delete_dropped(self) -> None:
        diffs = [diff_entry(old_path=".eslintrc", new_path=".eslintrc", deleted_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert deletes == [] and adds == [] and modifies == [] and renames == []

    def test_a_credential_file_leaves_the_index_when_deleted_changed_or_renamed_away(self) -> None:
        """Its record may predate the rule that now excludes the path, so the change must reach it."""
        diffs = [
            diff_entry(old_path=".kube/config", new_path=".kube/config", deleted_file=True),
            diff_entry(old_path="gcp/service-account.json", new_path="gcp/service-account.json"),
            diff_entry(old_path="keys/github_rsa", new_path="keys/github_rsa.md", renamed_file=True),
        ]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert deletes == [".kube/config", "gcp/service-account.json", "keys/github_rsa"]
        assert adds == ["keys/github_rsa.md"]
        assert modifies == [] and renames == []

    def test_a_non_credential_excluded_delete_is_still_dropped(self) -> None:
        diffs = [diff_entry(old_path="node_modules/x/index.js", new_path="node_modules/x/index.js", deleted_file=True)]
        deletes, _, _, _ = _classify_compare_diffs(diffs)
        assert deletes == []

    def test_dotfile_in_subdirectory_dropped(self) -> None:
        diffs = [diff_entry(old_path="src/.cache", new_path="src/.cache", new_file=True)]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert adds == []

    # --- Deduplication ---

    def test_duplicate_modify_deduplicated(self) -> None:
        diffs = [
            diff_entry(old_path="src/a.py", new_path="src/a.py"),
            diff_entry(old_path="src/a.py", new_path="src/a.py"),
        ]
        _, _, modifies, _ = _classify_compare_diffs(diffs)
        assert modifies == ["src/a.py"]

    def test_duplicate_add_deduplicated(self) -> None:
        diffs = [
            diff_entry(old_path="new.py", new_path="new.py", new_file=True),
            diff_entry(old_path="new.py", new_path="new.py", new_file=True),
        ]
        _, adds, _, _ = _classify_compare_diffs(diffs)
        assert adds == ["new.py"]

    def test_duplicate_delete_deduplicated(self) -> None:
        diffs = [
            diff_entry(old_path="gone.py", new_path="gone.py", deleted_file=True),
            diff_entry(old_path="gone.py", new_path="gone.py", deleted_file=True),
        ]
        deletes, _, _, _ = _classify_compare_diffs(diffs)
        assert deletes == ["gone.py"]

    def test_duplicate_rename_deduplicated(self) -> None:
        diffs = [
            diff_entry(old_path="old.py", new_path="new.py", renamed_file=True),
            diff_entry(old_path="old.py", new_path="new.py", renamed_file=True),
        ]
        _, _, _, renames = _classify_compare_diffs(diffs)
        assert renames == [("old.py", "new.py")]

    def test_mixed_batch_correct_partition(self) -> None:
        diffs = [
            diff_entry(old_path="del.py", new_path="del.py", deleted_file=True),
            diff_entry(old_path="add.py", new_path="add.py", new_file=True),
            diff_entry(old_path="mod.py", new_path="mod.py"),
            diff_entry(old_path="a.py", new_path="b.py", renamed_file=True),
        ]
        deletes, adds, modifies, renames = _classify_compare_diffs(diffs)
        assert deletes == ["del.py"]
        assert adds == ["add.py"]
        assert modifies == ["mod.py"]
        assert renames == [("a.py", "b.py")]

    def test_empty_diffs_returns_empty_lists(self) -> None:
        deletes, adds, modifies, renames = _classify_compare_diffs([])
        assert deletes == adds == modifies == renames == []

    # --- Object-attribute diff entries ---

    def test_object_attribute_diff_modify(self) -> None:
        diffs = [_AttrDiff("src/a.py", "src/a.py")]
        _, _, modifies, _ = _classify_compare_diffs(diffs)
        assert modifies == ["src/a.py"]

    def test_object_attribute_diff_rename(self) -> None:
        diffs = [_AttrDiff("old.py", "new.py", renamed_file=True)]
        _, _, _, renames = _classify_compare_diffs(diffs)
        assert renames == [("old.py", "new.py")]

    def test_object_attribute_diff_delete(self) -> None:
        diffs = [_AttrDiff("gone.py", "gone.py", deleted_file=True)]
        deletes, _, _, _ = _classify_compare_diffs(diffs)
        assert deletes == ["gone.py"]


# ===========================================================================
# 2. TestReconcileShaMoves — ReposSync._reconcile_sha_moves
# ===========================================================================


def _old_id(path: str) -> str:
    return f"/{_PROJECT_PATH}/-/blob/HEAD/{path}"


class TestReconcileShaMoves:
    """Tests for SHA-based delete+add promotion to rename."""

    async def test_sha_match_promotes_to_rename(self) -> None:
        c, _ = _make_incremental_connector()
        repos = ReposSync(c)

        # Existing record for old_path has SHA "sha-xyz"
        old_record = MagicMock()
        old_record.external_revision_id = "sha-xyz"
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={_old_id("old.py"): old_record})
        # New path "new.py" has same SHA in the tree
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("new.py", sha="sha-xyz")])
        )

        remaining_deletes, remaining_adds, extra_renames = await repos._reconcile_sha_moves(
            _PROJECT_ID, _PROJECT_PATH, ["old.py"], ["new.py"]
        )
        assert extra_renames == [("old.py", "new.py")]
        assert remaining_deletes == []
        assert remaining_adds == []

    async def test_sha_mismatch_not_promoted(self) -> None:
        c, _ = _make_incremental_connector()
        repos = ReposSync(c)

        old_record = MagicMock()
        old_record.external_revision_id = "sha-aaa"
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={_old_id("old.py"): old_record})
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("new.py", sha="sha-bbb")])
        )

        remaining_deletes, remaining_adds, extra_renames = await repos._reconcile_sha_moves(
            _PROJECT_ID, _PROJECT_PATH, ["old.py"], ["new.py"]
        )
        assert extra_renames == []
        assert remaining_deletes == ["old.py"]
        assert remaining_adds == ["new.py"]

    async def test_empty_deletes_no_op(self) -> None:
        c, _ = _make_incremental_connector()
        repos = ReposSync(c)

        remaining_deletes, remaining_adds, extra_renames = await repos._reconcile_sha_moves(
            _PROJECT_ID, _PROJECT_PATH, [], ["new.py"]
        )
        assert extra_renames == []
        assert remaining_deletes == []
        assert remaining_adds == ["new.py"]

    async def test_empty_adds_no_op(self) -> None:
        c, _ = _make_incremental_connector()
        repos = ReposSync(c)

        remaining_deletes, remaining_adds, extra_renames = await repos._reconcile_sha_moves(
            _PROJECT_ID, _PROJECT_PATH, ["old.py"], []
        )
        assert extra_renames == []
        assert remaining_deletes == ["old.py"]
        assert remaining_adds == []

    async def test_missing_old_record_skipped(self) -> None:
        c, _ = _make_incremental_connector()
        repos = ReposSync(c)

        c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={})
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("new.py", sha="sha-xyz")])
        )

        remaining_deletes, remaining_adds, extra_renames = await repos._reconcile_sha_moves(
            _PROJECT_ID, _PROJECT_PATH, ["old.py"], ["new.py"]
        )
        assert extra_renames == []
        assert remaining_deletes == ["old.py"]

    async def test_missing_stored_sha_skipped(self) -> None:
        c, _ = _make_incremental_connector()
        repos = ReposSync(c)

        old_record = MagicMock()
        old_record.external_revision_id = ""  # empty — no stored SHA
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={_old_id("old.py"): old_record})
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("new.py", sha="sha-xyz")])
        )

        remaining_deletes, remaining_adds, extra_renames = await repos._reconcile_sha_moves(
            _PROJECT_ID, _PROJECT_PATH, ["old.py"], ["new.py"]
        )
        assert extra_renames == []

    async def test_multiple_matches_all_promoted(self) -> None:
        c, _ = _make_incremental_connector()
        repos = ReposSync(c)

        records = {
            f"/my-group/my-project/-/blob/HEAD/old_{i}.py": MagicMock(external_revision_id=f"sha-{i}")
            for i in range(3)
        }
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(
            side_effect=lambda conn_id, ids: {i: records[i] for i in ids if i in records}
        )

        tree_entries = [tree_entry(f"new_{i}.py", sha=f"sha-{i}") for i in range(3)]
        c.runtime.paged_list = AsyncMock(return_value=paged_res(tree_entries))

        old_paths = [f"old_{i}.py" for i in range(3)]
        new_paths = [f"new_{i}.py" for i in range(3)]
        remaining_deletes, remaining_adds, extra_renames = await repos._reconcile_sha_moves(
            _PROJECT_ID, _PROJECT_PATH, old_paths, new_paths
        )
        assert len(extra_renames) == 3
        assert remaining_deletes == []
        assert remaining_adds == []


# ===========================================================================
# 3. TestSyncRepoIncremental — ReposSync._sync_repo_incremental
# ===========================================================================


class TestSyncRepoIncremental:
    """Orchestration tests for _sync_repo_incremental."""

    async def test_compare_failure_returns_false(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=fail_compare("force-push"))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))

        result = await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert result is False

    async def test_compare_data_none_returns_false(self) -> None:
        c, repos = _make_incremental_connector()
        res = MagicMock()
        res.success = True
        res.data = None
        c.runtime.ds_call = AsyncMock(return_value=res)
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))

        result = await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert result is False

    async def test_diff_limit_exceeded_returns_false(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [
            diff_entry(old_path=f"src/f{i}.py", new_path=f"src/f{i}.py")
            for i in range(GITLAB_COMPARE_DIFF_LIMIT)
        ]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))

        result = await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert result is False

    async def test_overflow_flag_returns_false(self) -> None:
        c, repos = _make_incremental_connector()
        res = MagicMock()
        res.success = True
        res.data = {"diffs": [], "overflow": True}
        res.error = None
        c.runtime.ds_call = AsyncMock(return_value=res)
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))

        result = await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert result is False

    async def test_empty_diffs_returns_true_no_writes(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_compare([]))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))

        result = await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert result is True
        repos._delete_code_files_by_paths.assert_not_called()
        repos._apply_code_renames.assert_not_called()
        repos._upsert_code_files_by_paths.assert_not_called()

    async def test_operation_order_deletes_before_renames_before_upserts(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [
            diff_entry(old_path="del.py", new_path="del.py", deleted_file=True),
            diff_entry(old_path="add.py", new_path="add.py", new_file=True),
            diff_entry(old_path="old.py", new_path="ren.py", renamed_file=True),
        ]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(return_value=(["del.py"], ["add.py"], []))

        call_order: list[str] = []
        repos._delete_code_files_by_paths = AsyncMock(
            side_effect=lambda *a, **kw: call_order.append("delete")
        )
        repos._apply_code_renames = AsyncMock(
            side_effect=lambda *a, **kw: call_order.append("rename") or True
        )
        repos._upsert_code_files_by_paths = AsyncMock(
            side_effect=lambda *a, **kw: call_order.append("upsert") or True
        )
        repos._cleanup_emptied_folders = AsyncMock()

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert call_order.index("delete") < call_order.index("rename")
        assert call_order.index("rename") < call_order.index("upsert")

    async def test_removed_paths_passed_to_cleanup(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [diff_entry(old_path="del.py", new_path="del.py", deleted_file=True)]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(return_value=(["del.py"], [], []))

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        call_args = repos._cleanup_emptied_folders.call_args
        removed_paths = call_args.args[2]
        assert "del.py" in removed_paths

    async def test_sha_reconcile_extra_renames_appended(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [
            diff_entry(old_path="del.py", new_path="del.py", deleted_file=True),
            diff_entry(old_path="add.py", new_path="add.py", new_file=True),
        ]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(
            return_value=([], [], [("del.py", "add.py")])
        )

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        repos._apply_code_renames.assert_called_once()
        renames_arg = repos._apply_code_renames.call_args.args[2]
        assert ("del.py", "add.py") in renames_arg

    async def test_adds_and_modifies_merged_for_upsert(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [
            diff_entry(old_path="add.py", new_path="add.py", new_file=True),
            diff_entry(old_path="mod.py", new_path="mod.py"),
        ]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], ["add.py"], []))

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        upsert_paths = repos._upsert_code_files_by_paths.call_args.args[2]
        assert "add.py" in upsert_paths
        assert "mod.py" in upsert_paths

    async def test_no_cleanup_when_no_removed_paths(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [diff_entry(old_path="add.py", new_path="add.py", new_file=True)]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], ["add.py"], []))

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        repos._cleanup_emptied_folders.assert_not_called()

    async def test_compare_uses_straight_true(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=ok_compare([]))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        ds_call_kwargs = c.runtime.ds_call.call_args.kwargs
        assert ds_call_kwargs.get("straight") is True


# ===========================================================================
# 4. TestApplyCodeRenames — ReposSync._apply_code_renames
# ===========================================================================


class TestApplyCodeRenames:
    """Tests for rename / move handling with tree-API resolution."""

    async def test_pure_rename_calls_on_records_moved(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)

        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("b.py", name="b.py", sha="sha-new")])
        )
        repos._ensure_folder_records_for_paths = AsyncMock()
        repos._delete_code_files_by_paths = AsyncMock()
        repos._upsert_code_files_by_paths = AsyncMock(return_value=True)

        await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("a.py", "b.py")])

        c.data_entities_processor.on_records_moved.assert_called_once()
        moves = c.data_entities_processor.on_records_moved.call_args.args[0]
        _, new_record, _ = moves[0]
        assert new_record.source_created_at is None
        assert new_record.source_updated_at is None

    async def test_a_folder_that_could_not_be_saved_leaves_the_step_unfinished(self) -> None:
        """Its files would be saved below a folder that is missing or in the trash, and the checkpoint move past it."""
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("src/b.py", name="b.py", sha="sha-new")])
        )
        repos._stored_by_external_ids = AsyncMock(return_value={})
        real, folders_fail = repos._process_records, []

        async def process(updates: list) -> bool:
            if any("/-/tree/" in u.external_record_id for u in updates):
                folders_fail.append(updates)
                return False
            return await real(updates)

        repos._process_records = process

        assert await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("a.py", "src/b.py")]) is False
        assert await repos._upsert_code_files_by_paths(_PROJECT_ID, _PROJECT_PATH, ["src/b.py"]) is False
        assert len(folders_fail) == 2

    async def test_cross_directory_move_sets_correct_parent_external_id(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)

        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("src/b.py", name="b.py", sha="sha-new")])
        )
        repos._ensure_folder_records_for_paths = AsyncMock()

        await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("lib/a.py", "src/b.py")])

        moves = c.data_entities_processor.on_records_moved.call_args.args[0]
        _, new_record, _ = moves[0]
        assert new_record.parent_external_record_id is not None
        assert "/-/tree/" in new_record.parent_external_record_id

    async def test_root_level_rename_has_no_parent(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)

        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("b.py", name="b.py", sha="sha-new")])
        )
        repos._ensure_folder_records_for_paths = AsyncMock()

        await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("a.py", "b.py")])

        moves = c.data_entities_processor.on_records_moved.call_args.args[0]
        _, new_record, _ = moves[0]
        assert new_record.parent_external_record_id is None

    async def test_unresolved_name_falls_back_to_delete_plus_add(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)

        # Tree does not return new path — name resolution fails
        c.runtime.paged_list = AsyncMock(return_value=paged_res([]))
        repos._ensure_folder_records_for_paths = AsyncMock()
        repos._delete_code_files_by_paths = AsyncMock()
        repos._upsert_code_files_by_paths = AsyncMock(return_value=True)

        await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("a.py", "b.py")])

        repos._delete_code_files_by_paths.assert_called_once()
        repos._upsert_code_files_by_paths.assert_called_once()
        c.data_entities_processor.on_records_moved.assert_not_called()

    async def test_dotfile_new_target_deletes_old_only(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)

        c.runtime.paged_list = AsyncMock(return_value=paged_res([]))
        repos._ensure_folder_records_for_paths = AsyncMock()
        repos._delete_code_files_by_paths = AsyncMock()

        await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("a.py", ".hidden")])

        repos._delete_code_files_by_paths.assert_called_once()
        c.data_entities_processor.on_records_moved.assert_not_called()

    async def test_empty_renames_is_noop(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)
        repos._ensure_folder_records_for_paths = AsyncMock()

        result = await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [])

        assert result is True
        c.data_entities_processor.on_records_moved.assert_not_called()

    async def test_external_record_id_uses_blob_web_path(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)

        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("src/new.py", name="new.py", sha="sha-x")])
        )
        repos._ensure_folder_records_for_paths = AsyncMock()

        await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("src/old.py", "src/new.py")])

        moves = c.data_entities_processor.on_records_moved.call_args.args[0]
        _, new_record, _ = moves[0]
        assert "/-/blob/" in new_record.external_record_id


# ===========================================================================
# 5. TestCleanupEmptiedFolders — ReposSync._cleanup_emptied_folders
# ===========================================================================


def _tree(path: str) -> str:
    return f"/{_PROJECT_PATH}/-/tree/HEAD/{path}"


def _wire_cleanup(c: MagicMock, folders: dict[str, str], children: list[dict]) -> MagicMock:
    """Stored folders ({path: record id}) and the live records hanging under them; returns the transaction's store."""
    from contextlib import asynccontextmanager

    c.data_entities_processor.get_records_by_external_ids = AsyncMock(
        side_effect=lambda conn_id, ids: {i: MagicMock(id=folders[p]) for p in folders for i in ids if i == _tree(p)}
    )
    rows = [{"connectorId": c.connector_id, "isDeleted": False, **row} for row in children]
    tx = MagicMock(get_nodes_by_field_in=AsyncMock(
        side_effect=lambda coll, field, values, **_: [r for r in rows if r["externalParentId"] in values]
    ))

    @asynccontextmanager
    async def transaction(*_: object, **__: object) -> AsyncIterator[MagicMock]:
        yield tx

    c.data_store_provider = MagicMock(transaction=transaction)
    return tx


def _deleted(c: MagicMock) -> list[str]:
    return [i for call_ in c.data_entities_processor.on_records_deleted_cascade.await_args_list for i in call_.args[0]]


class TestCleanupEmptiedFolders:
    """Folders that lost their last file are removed, deepest first, in batches."""

    async def test_empty_removed_paths_is_noop(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, [])
        c.data_entities_processor.get_records_by_external_ids.assert_not_called()
        c.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    async def test_root_file_deletion_no_parent_dirs(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["root.py"])
        c.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    async def test_emptied_folder_deleted(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        _wire_cleanup(c, {"src": "src-id"}, [])
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["src/file.py"])
        assert _deleted(c) == ["src-id"]

    async def test_folder_with_remaining_children_kept(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        _wire_cleanup(c, {"src": "src-id"}, [{"externalParentId": _tree("src"), "externalRecordId": "x"}])
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["src/file.py"])
        assert _deleted(c) == []

    async def test_a_child_in_the_trash_does_not_hold_the_folder(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        _wire_cleanup(c, {"src": "src-id"}, [{"externalParentId": _tree("src"), "externalRecordId": "x", "isDeleted": True}])
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["src/file.py"])
        assert _deleted(c) == ["src-id"]

    async def test_folder_never_stored_skipped(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        _wire_cleanup(c, {}, [])
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["src/file.py"])
        c.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    async def test_nested_cascade_deepest_first(self) -> None:
        """Delete src/a/b/file.py: b, then a, then src go, in that order, in one delete."""
        c = make_mock_connector()
        repos = ReposSync(c)
        _wire_cleanup(
            c, {"src/a/b": "b-id", "src/a": "a-id", "src": "src-id"},
            [{"externalParentId": _tree("src"), "externalRecordId": _tree("src/a")},
             {"externalParentId": _tree("src/a"), "externalRecordId": _tree("src/a/b")}],
        )
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["src/a/b/file.py"])
        assert _deleted(c) == ["b-id", "a-id", "src-id"]
        assert c.data_entities_processor.on_records_deleted_cascade.await_count == 1

    async def test_partial_dir_move_keeps_folder(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        _wire_cleanup(c, {"src": "src-id"}, [{"externalParentId": _tree("src"), "externalRecordId": "other.py"}])
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["src/moved.py"])
        assert _deleted(c) == []

    async def test_a_big_clean_up_reads_and_deletes_in_chunks(self) -> None:
        """1,200 emptied folders: the store is read and written once per chunk of 500, not once per folder."""
        c = make_mock_connector()
        repos = ReposSync(c)
        paths = [f"d{i}/f.py" for i in range(1_200)]
        tx = _wire_cleanup(c, {f"d{i}": f"id-{i}" for i in range(1_200)}, [])
        await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, paths)
        assert len(_deleted(c)) == 1_200
        assert c.data_entities_processor.get_records_by_external_ids.await_count == 3
        assert tx.get_nodes_by_field_in.await_count == 3
        assert c.data_entities_processor.on_records_deleted_cascade.await_count == 3

    async def test_a_failed_delete_raises(self) -> None:
        c = make_mock_connector()
        repos = ReposSync(c)
        _wire_cleanup(c, {"src": "src-id"}, [])
        c.data_entities_processor.on_records_deleted_cascade = AsyncMock(return_value={"success": False, "reason": "boom"})
        with pytest.raises(RuntimeError):
            await repos._cleanup_emptied_folders(_PROJECT_ID, _PROJECT_PATH, ["src/file.py"])


# ===========================================================================
# 6. TestSyncRepoMainRouting — ReposSync.run
# ===========================================================================


class TestSyncRepoMainRouting:
    """Tests for repos.run — routing between full/incremental/no-op."""

    async def test_branch_fetch_failure_returns_early(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=False, data=None, error="err"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_not_called()

    async def test_no_commit_sha_returns_early(self) -> None:
        c, repos = _make_incremental_connector()
        branch = MagicMock(success=True, data=MagicMock())
        branch.data.commit = {}  # no 'id' key → no SHA
        c.runtime.ds_call = AsyncMock(return_value=branch)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_not_called()

    async def test_no_checkpoint_runs_full_sync(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=branch_res("sha-new"))
        repos._get_code_repo_checkpoint = AsyncMock(return_value=(None, None, None))
        repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.COMPLETE)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_called_once_with(_PROJECT_ID, _PROJECT_PATH, "sha-new")
        repos._update_code_repo_checkpoint.assert_called_once_with(_PROJECT_ID, "sha-new", _PROJECT_PATH, "main", stamp=True)

    async def test_a_project_path_change_walks_the_whole_tree(self) -> None:
        """Code records are keyed by the path: after a rename only a walk re-keys them."""
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=branch_res("same-sha"))
        repos._get_code_repo_checkpoint = AsyncMock(return_value=("same-sha", "acme/old-name", "main"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_called_once_with(_PROJECT_ID, _PROJECT_PATH, "same-sha")
        repos._update_code_repo_checkpoint.assert_called_once_with(_PROJECT_ID, "same-sha", _PROJECT_PATH, "main", stamp=True)

    async def test_unchanged_head_skips_all_sync(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=branch_res("same-sha"))
        repos._get_code_repo_checkpoint = AsyncMock(return_value=("same-sha", _PROJECT_PATH, "main"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_not_called()
        repos._update_code_repo_checkpoint.assert_not_called()

    async def test_incremental_success_updates_checkpoint(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
        repos._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", _PROJECT_PATH, "main"))
        repos._sync_repo_incremental = AsyncMock(return_value=True)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._update_code_repo_checkpoint.assert_called_once_with(_PROJECT_ID, "new-sha", _PROJECT_PATH, "main", stamp=True)
        repos._sync_repo_full.assert_not_called()

    async def test_incremental_failure_falls_back_to_full_sync(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
        repos._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", _PROJECT_PATH, "main"))
        repos._sync_repo_incremental = AsyncMock(return_value=False)
        repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.COMPLETE)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_called_once_with(_PROJECT_ID, _PROJECT_PATH, "new-sha")

    async def test_incremental_raise_falls_back_to_full_sync(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
        repos._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", _PROJECT_PATH, "main"))
        repos._sync_repo_incremental = AsyncMock(side_effect=RuntimeError("graph fail"))
        repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.COMPLETE)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._sync_repo_full.assert_called_once_with(_PROJECT_ID, _PROJECT_PATH, "new-sha")
        # The interrupted pass may have left folders it owed a cleanup; a compare from
        # last_sha next run names them again, so the checkpoint stays.
        repos._update_code_repo_checkpoint.assert_not_called()

    async def test_incremental_failure_checkpoint_updated_on_full_success(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
        repos._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", _PROJECT_PATH, "main"))
        repos._sync_repo_incremental = AsyncMock(return_value=False)
        repos._sync_repo_full = AsyncMock(return_value=WalkOutcome.COMPLETE)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        repos._update_code_repo_checkpoint.assert_called_once_with(_PROJECT_ID, "new-sha", _PROJECT_PATH, "main", stamp=True)

    async def test_an_unreadable_applying_marker_is_not_read_as_a_clean_checkpoint(self) -> None:
        """The commit read once and the marker read failing: a clean checkpoint would let the unchanged-commit path rewrite it
        with ``applying`` off and the records of the interrupted sync never reconciled."""
        from app.connectors.sources.gitlab.repos import _code_sync_point_key

        c, repos = _make_incremental_connector()
        del repos._get_code_repo_checkpoint  # the real reads
        c.runtime.ds_call = AsyncMock(return_value=branch_res("sha-a"))
        stored = {"last_commit_sha": "sha-a", "project_path": _PROJECT_PATH, "branch": "old", "applying": True}
        reads: list[str] = []

        async def read_sync_point(key: str) -> dict | None:
            if key != _code_sync_point_key(_PROJECT_ID):
                return None
            reads.append(key)
            if len(reads) > 1:
                raise RuntimeError("store down")
            return dict(stored)

        c.record_sync_point.read_sync_point = AsyncMock(side_effect=read_sync_point)
        repos._keep_stored_code = AsyncMock()

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._update_code_repo_checkpoint.assert_not_called()
        repos._sync_repo_full.assert_not_called()
        repos._keep_stored_code.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH)
        assert any("checkpoint could not be read" in str(call.args[0]) for call in c.note_sync_problem.call_args_list)

    async def test_an_unreadable_checkpoint_does_not_let_git_list_on_the_keep_point_stamp(self) -> None:
        """The stamp is valid with no checkpoint; a checkpoint that could not be read is not "no checkpoint"."""
        from app.connectors.sources.gitlab.code_scheme import code_scheme_key
        from app.connectors.sources.gitlab.git_sync import STAMP_VERSION, GitApi

        c, repos = _make_incremental_connector()
        scheme = {"stampV": STAMP_VERSION, "stampNonce": "n1", "stampSha": "sha-a"}

        async def read_sync_point(key: str) -> dict | None:
            if key == code_scheme_key(_PROJECT_ID):
                return scheme
            raise RuntimeError("store down")

        c.record_sync_point.read_sync_point = AsyncMock(side_effect=read_sync_point)
        repos.git.mode = "git"
        repos.git.open = AsyncMock(return_value=GitApi("unused"))
        repos._stored_code_has_encoded_ids = AsyncMock(return_value=True)

        opened = await repos._open_git(_PROJECT_ID, _PROJECT_PATH, "sha-b")

        assert opened == GitApi("state_unreadable")
        repos.git.open.assert_not_awaited()


# ===========================================================================
# 7. TestModifyFiresReindex — on_new_records event for modify operations
# ===========================================================================


class TestModifyFiresReindex:
    """Verify that in-place modifies trigger on_new_records and NOT on_record_deleted."""

    async def test_modify_calls_on_new_records(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [diff_entry(old_path="src/a.py", new_path="src/a.py")]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))
        repos._upsert_code_files_by_paths = AsyncMock(return_value=True)
        repos.build_code_file_records = AsyncMock()

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        repos._upsert_code_files_by_paths.assert_called_once()
        upsert_paths = repos._upsert_code_files_by_paths.call_args.args[2]
        assert "src/a.py" in upsert_paths

    async def test_modify_does_not_call_on_record_deleted(self) -> None:
        c, repos = _make_incremental_connector()
        diffs = [diff_entry(old_path="src/a.py", new_path="src/a.py")]
        c.runtime.ds_call = AsyncMock(return_value=ok_compare(diffs))
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))
        repos._upsert_code_files_by_paths = AsyncMock(return_value=True)
        repos._delete_code_files_by_paths = AsyncMock()

        await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        repos._delete_code_files_by_paths.assert_not_called()


# ===========================================================================
# Compare overflow — falls back to full sync
# ===========================================================================


class TestCompareOverflow:
    async def test_overflow_flag_returns_false(self) -> None:
        """When compare_commits has overflow=True, incremental returns False."""
        c, repos = _make_incremental_connector()
        overflow_data = {"diffs": [], "overflow": True}
        overflow_res = MagicMock(success=True, data=overflow_data, error=None)
        c.runtime.ds_call = AsyncMock(return_value=overflow_res)

        result = await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert result is False

    async def test_too_many_diffs_returns_false(self) -> None:
        """When diffs count >= GITLAB_COMPARE_DIFF_LIMIT, incremental returns False."""
        c, repos = _make_incremental_connector()
        diffs = [diff_entry(old_path=f"file{i}.py", new_path=f"file{i}.py") for i in range(GITLAB_COMPARE_DIFF_LIMIT)]
        overflow_res = MagicMock(success=True, data={"diffs": diffs, "overflow": False}, error=None)
        c.runtime.ds_call = AsyncMock(return_value=overflow_res)

        result = await repos._sync_repo_incremental(_PROJECT_ID, _PROJECT_PATH, _FROM_SHA, _TO_SHA)
        assert result is False


# ===========================================================================
# _resolve_blob_sha_by_path — not found path
# ===========================================================================


class TestResolveBlobShaByPath:
    async def test_empty_tree_result_returns_none_sha(self) -> None:
        """When list_repo_tree returns empty, sha_map has no entries."""
        c, repos = _make_incremental_connector()
        repos._reconcile_sha_moves = AsyncMock(return_value=([], [], []))

        empty_res = MagicMock(success=True, data=[], error=None)
        c.runtime.paged_list = AsyncMock(return_value=empty_res)

        sha_map, all_ok = await repos._resolve_blob_sha_by_path(
            _PROJECT_ID, ["src/newfile.py"], ref="HEAD"
        )
        assert sha_map == {} or "src/newfile.py" not in sha_map

    async def test_api_failure_marks_not_ok(self) -> None:
        """When list_repo_tree fails, all_ok is False."""
        c, repos = _make_incremental_connector()
        fail_res = MagicMock(success=False, data=None, error="forbidden")
        c.runtime.paged_list = AsyncMock(return_value=fail_res)

        sha_map, all_ok = await repos._resolve_blob_sha_by_path(
            _PROJECT_ID, ["src/file.py"], ref="HEAD"
        )
        assert all_ok is False


# ===========================================================================
# Record version continuity on the incremental paths
# ===========================================================================


class TestBlobRecordVersion:
    async def test_upsert_leaves_version_zero_for_processor(self) -> None:
        """GitLab emits version=0; ``_process_record`` carries/bumps the stored value."""
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)
        repos._ensure_folder_records_for_paths = AsyncMock()
        repos._process_records = AsyncMock()
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("src/main.py", sha="sha-new")])
        )

        await repos._upsert_code_files_by_paths(_PROJECT_ID, _PROJECT_PATH, ["src/main.py"])

        updates = repos._process_records.call_args.args[0]
        assert updates[0].record.version == 0

    async def test_upsert_of_unseen_blob_starts_at_zero(self) -> None:
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)
        repos._ensure_folder_records_for_paths = AsyncMock()
        repos._process_records = AsyncMock()
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("src/main.py", sha="sha-new")])
        )

        await repos._upsert_code_files_by_paths(_PROJECT_ID, _PROJECT_PATH, ["src/main.py"])

        updates = repos._process_records.call_args.args[0]
        assert updates[0].record.version == 0

    async def test_rename_leaves_version_zero_for_on_records_moved(self) -> None:
        """Rename emits version=0; ``on_records_moved`` carries/bumps from the old vertex."""
        c, repos = _make_incremental_connector()
        repos = ReposSync(c)
        repos._ensure_folder_records_for_paths = AsyncMock()
        c.runtime.paged_list = AsyncMock(
            return_value=paged_res([tree_entry("src/b.py", name="b.py", sha="sha-new")])
        )

        await repos._apply_code_renames(_PROJECT_ID, _PROJECT_PATH, [("lib/a.py", "src/b.py")])

        moves = c.data_entities_processor.on_records_moved.call_args.args[0]
        old_external_id, new_record, _ = moves[0]
        assert old_external_id == f"/{_PROJECT_PATH}/-/blob/HEAD/lib/a.py"
        assert new_record.version == 0
        assert new_record.source_created_at is None
        assert new_record.source_updated_at is None

class TestPathPolicy:
    """GitLab applies the same path policy as GitHub: .gitattributes and admin excludes (P-1, P-7)."""

    async def test_gitattributes_and_exclude_filter_shape_the_diff(self) -> None:
        c, repos = _make_incremental_connector()
        gitattributes = MagicMock(success=True, data=MagicMock(
            content=base64.b64encode(b"gen/** linguist-generated\n").decode()))
        c.runtime.ds_call = AsyncMock(side_effect=[branch_res("new-sha"), gitattributes])
        c.sync_filters = FilterCollection.model_validate({"filters": [{
            "key": SyncFilterKey.EXCLUDE_PATHS.value, "type": "list", "operator": "in",
            "value": ["docs/"]}]})
        repos._get_code_repo_checkpoint = AsyncMock(return_value=("new-sha", _PROJECT_PATH, "main"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")
        diffs = [diff_entry(old_path=p, new_path=p) for p in ("src/a.py", "gen/b.py", "docs/c.py")]

        _, _, modifies, _ = _classify_compare_diffs(diffs, repos._policy)
        assert modifies == ["src/a.py"]
        assert c.runtime.ds_call.await_args_list[1].kwargs["ref"] == "new-sha"

    async def test_an_unreadable_gitattributes_excludes_nothing_extra(self) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(side_effect=RuntimeError("boom"))

        read = await repos._load_linguist_exclusions(_PROJECT_ID, "sha")

        assert read.state == "failed"
        assert not read.rules.rules

    @pytest.mark.parametrize(("answer", "state"), [
        (MagicMock(success=False, status_code=404, error="404 File Not Found"), "absent"),
        (MagicMock(success=False, status_code=404, error="404 Commit Not Found"), "failed"),
        (MagicMock(success=False, status_code=404, error="404 Project Not Found"), "failed"),
        (MagicMock(success=False, status_code=404, error=None), "failed"),
        (MagicMock(success=True, data=MagicMock(content="")), "absent"),
        (MagicMock(success=True, data=MagicMock(content=base64.b64encode(b"gen/** linguist-generated\n").decode())), "rules"),
        (MagicMock(success=False, status_code=500, error="oops"), "failed"),
        (MagicMock(success=False, status_code=401, error="no"), "failed"),
        (MagicMock(success=True, data=MagicMock(content="@@not base64@@")), "failed"),
    ])
    async def test_the_read_tells_absent_rules_and_failed_apart(self, answer: MagicMock, state: str) -> None:
        c, repos = _make_incremental_connector()
        c.runtime.ds_call = AsyncMock(return_value=answer)

        read = await repos._load_linguist_exclusions(_PROJECT_ID, "sha")

        assert read.state == state
        assert bool(read.rules.rules) is (state == "rules")


_GITATTRIBUTES_FORCING_IN = b"vendor/ours/** -linguist-vendored -linguist-generated\n"


def _policy_world(
    *, scheme: dict | None, gitattributes: object, stored_folders: list[str],
) -> tuple[MagicMock, ReposSync]:
    """A project whose code was synced at ``old-sha`` (head is now ``new-sha``) holding the given folder records."""
    from app.connectors.sources.gitlab.code_scheme import code_scheme_key

    c, repos = _make_incremental_connector()
    prefix = f"/{_PROJECT_PATH}/-/tree/HEAD/"

    async def ds_call(method: object, **kwargs: object) -> object:
        if kwargs.get("file_path") == ".gitattributes":
            if isinstance(gitattributes, Exception):
                raise gitattributes
            return gitattributes
        return branch_res("new-sha")

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    c.runtime.paged_list = AsyncMock()
    c.data_source = MagicMock()
    nodes = [{"_key": f"key:{p}", "externalRecordId": prefix + p, "isDeleted": False} for p in stored_folders]
    nodes.append({"_key": "key:file", "externalRecordId": f"/{_PROJECT_PATH}/-/blob/HEAD/vendor/x.py", "isDeleted": False})
    async def read_nodes(*, collection: str, **_: object) -> list[dict]:
        if collection == "codeFiles":  # the exact scan of stored ids: the stored file's path rebuilds its id
            return [{"_key": "key:file", "filePath": "vendor/x.py"}]
        return nodes

    stored = MagicMock(
        get_nodes_by_filters=AsyncMock(side_effect=read_nodes),
        get_record_group_by_external_id=AsyncMock(return_value=MagicMock(id="group")),
    )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transaction(*_: object, **__: object) -> AsyncIterator[MagicMock]:
        yield stored

    c.data_store_provider = MagicMock(transaction=transaction)

    async def read_sync_point(key: str) -> dict | None:
        return scheme if key == code_scheme_key(_PROJECT_ID) else None

    c.record_sync_point.read_sync_point = AsyncMock(side_effect=read_sync_point)
    repos._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", _PROJECT_PATH, "main"))
    repos._sync_repo_incremental = AsyncMock(return_value=True)
    return c, repos


def _scheme_writes(c: MagicMock) -> list[dict]:
    from app.connectors.sources.gitlab.code_scheme import code_scheme_key

    return [
        w.args[1] for w in c.record_sync_point.update_sync_point.await_args_list
        if w.args[0] == code_scheme_key(_PROJECT_ID)
    ]


class TestPolicyCleanupWithoutWalk:
    FOLDERS = ["vendor", "vendor/ours", "a/b/node_modules", "src", "src/lib"]

    async def test_policy_cleanup_without_walk(self) -> None:
        gitattributes = MagicMock(success=True, data=MagicMock(
            content=base64.b64encode(_GITATTRIBUTES_FORCING_IN).decode()))
        c, repos = _policy_world(scheme=None, gitattributes=gitattributes, stored_folders=self.FOLDERS)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        removed = sorted(w.args[0] for w in c.data_entities_processor.on_record_deleted.await_args_list)
        # vendor/ours is forced in by .gitattributes, which keeps its parent vendor too.
        assert removed == ["key:a/b/node_modules"]
        # Nothing but the branch lookup and the .gitattributes read the run already makes.
        assert [w.kwargs.get("file_path") for w in c.runtime.ds_call.await_args_list] == [None, ".gitattributes"]
        c.runtime.paged_list.assert_not_awaited()
        repos._sync_repo_full.assert_not_awaited()
        repos._sync_repo_incremental.assert_awaited_once_with(_PROJECT_ID, _PROJECT_PATH, "old-sha", "new-sha")
        assert _scheme_writes(c) == [{"folderPolicy": 1, "builtinRules": BUILTIN_RULES_VERSION, "keepOnFullSync": True}]

    async def test_a_vendor_folder_nothing_forces_in_is_removed_and_the_version_written(self) -> None:
        absent = MagicMock(success=False, status_code=404, error="404 File Not Found")
        c, repos = _policy_world(scheme=None, gitattributes=absent, stored_folders=self.FOLDERS)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        removed = sorted(w.args[0] for w in c.data_entities_processor.on_record_deleted.await_args_list)
        assert removed == ["key:a/b/node_modules", "key:vendor", "key:vendor/ours"]
        assert len(_scheme_writes(c)) == 1
        repos._sync_repo_incremental.assert_awaited_once()

    @pytest.mark.parametrize("stored", [
        {"folderPolicy": 1, "builtinRules": BUILTIN_RULES_VERSION}, ])
    async def test_a_current_version_reads_no_records(self, stored: dict) -> None:
        absent = MagicMock(success=False, status_code=404, error="404 File Not Found")
        c, repos = _policy_world(scheme=stored, gitattributes=absent, stored_folders=self.FOLDERS)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        c.data_entities_processor.on_record_deleted.assert_not_awaited()
        assert _scheme_writes(c) == []

    @pytest.mark.parametrize("stored", [
        {"folderPolicy": 0, "builtinRules": BUILTIN_RULES_VERSION}, {"folderPolicy": 1, "builtinRules": 0},
        {"folderPolicy": 2, "builtinRules": BUILTIN_RULES_VERSION}, {"folderPolicy": "1", "builtinRules": BUILTIN_RULES_VERSION}, {"folderPolicy": True, "builtinRules": BUILTIN_RULES_VERSION},
    ])
    async def test_any_other_version_is_cleaned_up(self, stored: dict) -> None:
        absent = MagicMock(success=False, status_code=404, error="404 File Not Found")
        c, repos = _policy_world(scheme=stored, gitattributes=absent, stored_folders=["vendor"])

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        assert [w.args[0] for w in c.data_entities_processor.on_record_deleted.await_args_list] == ["key:vendor"]

    async def test_policy_cleanup_waits_without_gitattributes(self) -> None:
        for unreadable in (
            RuntimeError("boom"), MagicMock(success=False, status_code=500, error="oops"),
            MagicMock(success=False, status_code=404, error="404 Commit Not Found"),
            MagicMock(success=False, status_code=404, error="404 Project Not Found"),
        ):
            c, repos = _policy_world(scheme=None, gitattributes=unreadable, stored_folders=self.FOLDERS)

            await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

            c.data_entities_processor.on_record_deleted.assert_not_awaited()
            assert _scheme_writes(c) == []
            assert repos._rules_known is False  # a walk in this run keeps every folder as stored
            repos._sync_repo_incremental.assert_awaited_once()  # the run itself goes on

    @pytest.mark.parametrize(("gitattributes", "written"), [
        (MagicMock(success=False, status_code=404, error="404 File Not Found"), True),
        (MagicMock(success=False, status_code=500, error="oops"), False),
    ])
    async def test_a_first_walk_writes_the_version_only_when_the_rules_were_known(
        self, gitattributes: MagicMock, written: bool,
    ) -> None:
        """A complete first walk removed every folder the rules refuse, so the version is current: unless the rules were not
        known, when it may have kept (or dropped) the wrong ones and the clean-up must still run later."""
        c, repos = _policy_world(scheme=None, gitattributes=gitattributes, stored_folders=[])
        repos._get_code_repo_checkpoint = AsyncMock(return_value=(None, None, None))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        repos._sync_repo_full.assert_awaited_once()
        assert bool(_scheme_writes(c)) is written

    async def test_a_trashed_folder_is_not_removed_again(self) -> None:
        """A folder already in the trash is left alone: removing it again would run the purge cascade."""
        absent = MagicMock(success=False, status_code=404, error="404 File Not Found")
        c, repos = _policy_world(scheme=None, gitattributes=absent, stored_folders=["vendor", "node_modules"])
        nodes = await c.data_store_provider.transaction().__aenter__()
        rows = await nodes.get_nodes_by_filters(collection="records")
        rows[0]["isDeleted"] = True  # vendor is in the trash
        nodes.get_nodes_by_filters = AsyncMock(return_value=rows)

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        assert [w.args[0] for w in c.data_entities_processor.on_record_deleted.await_args_list] == ["key:node_modules"]

    async def test_a_failed_removal_does_not_write_the_version(self) -> None:
        absent = MagicMock(success=False, status_code=404, error="404 File Not Found")
        c, repos = _policy_world(scheme=None, gitattributes=absent, stored_folders=["vendor"])
        c.data_entities_processor.on_record_deleted = AsyncMock(side_effect=RuntimeError("graph down"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        assert _scheme_writes(c) == []
        repos._sync_repo_incremental.assert_awaited_once()

    async def test_an_unreadable_keep_point_waits(self) -> None:
        absent = MagicMock(success=False, status_code=404, error="404 File Not Found")
        c, repos = _policy_world(scheme=None, gitattributes=absent, stored_folders=["vendor"])
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=RuntimeError("store down"))

        await repos.run(_PROJECT_ID, _PROJECT_PATH, "main")

        c.data_entities_processor.on_record_deleted.assert_not_awaited()
        assert _scheme_writes(c) == []


# ===========================================================================
# Code ids hold the raw path; links encode it
# ===========================================================================

# GitLab's escape_path keeps the RFC 3986 path characters (live: "C++.yml" and "R&D (FP).md" unchanged).
_GITLAB_SAFE = "/-._~!$&'()*+,;=:@"


@pytest.mark.parametrize("path", [
    "User Guide.md", "a#b.md", "100%.md", "q?.md", "emoji \U0001f680.md", "日本語.md",
    "é.md", "é.md",  # the same name in NFC and NFD: two git paths, two ids
    "my docs/sub dir/x.md", "é/x.md", "%C3%A9/x.md", "C++.yml", "a+b.md", "plain/x.md",
])
@pytest.mark.parametrize("kind", ["blob", "tree"])
async def test_walk_and_compare_build_the_same_id(path: str, kind: str) -> None:
    from urllib.parse import quote

    from app.connectors.sources.gitlab.repos import (
        _code_blob_web_path,
        _code_tree_web_path,
    )

    encoded = quote(path, safe=_GITLAB_SAFE)
    node = {"path": path, "name": path.rsplit("/", 1)[-1], "type": kind,
            "webPath": f"/{_PROJECT_PATH}/-/{kind}/{_TO_SHA}/{encoded}"}

    entry = ReposSync(make_mock_connector())._rekey_entry(node, _PROJECT_PATH, _TO_SHA, kind)

    build = _code_blob_web_path if kind == "blob" else _code_tree_web_path
    assert entry["webPath"] == build(_PROJECT_PATH, path)  # what the compare path builds
    stored_by_older_build = f"/{_PROJECT_PATH}/-/{kind}/HEAD/{encoded}"
    assert entry["movedFrom"] == (None if encoded == path else stored_by_older_build)


async def test_code_paths_are_not_decoded_twice() -> None:
    from app.models.entities import CodeFileRecord

    c = make_mock_connector()
    repos = ReposSync(c)
    # A file literally named "a%20b.md", with the raw link an older incremental wrote: its stored git
    # path is used as it is; decoding that link would ask for "a b.md".
    record = CodeFileRecord(
        record_name="a%20b.md", record_type="CODE_FILE", external_record_id=f"/{_PROJECT_PATH}/-/blob/HEAD/a%20b.md",
        version=0, origin="CONNECTOR", connector_name="GITLAB", connector_id="gitlab-conn-1",
        external_record_group_id=f"{_PROJECT_ID}-code-repository", file_path="a%20b.md", commit_sha=_TO_SHA,
        weburl=f"https://gitlab.com/{_PROJECT_PATH}/-/blob/{_TO_SHA}/a%20b.md",
    )
    c.runtime.ds_call_async = AsyncMock(return_value=MagicMock(success=True, status_code=200, data=b"x"))
    assert [chunk async for chunk in repos._fetch_code_file_content(record)] == [b"x"]
    assert c.runtime.ds_call_async.await_args.kwargs["file_path"] == "a%20b.md"

    # The incremental's links are URLs: the path is encoded there, while the id keeps it raw.
    c.runtime.paged_list = AsyncMock(return_value=paged_res([tree_entry("docs/User Guide.md")]))
    repos.build_code_file_records = AsyncMock(return_value=True)
    await repos._upsert_code_files_by_paths(_PROJECT_ID, _PROJECT_PATH, ["docs/User Guide.md"], ref=_TO_SHA)
    [node] = repos.build_code_file_records.await_args.args[0]
    assert node["webPath"] == f"/{_PROJECT_PATH}/-/blob/HEAD/docs/User Guide.md"
    assert node["webUrl"] == f"https://gitlab.com/{_PROJECT_PATH}/-/blob/HEAD/docs/User%20Guide.md"


async def _backfill_paths(nodes: list[dict]) -> set[str]:
    """The repository paths the timestamp backfill asks GitLab about for these stored nodes."""
    from contextlib import asynccontextmanager

    c = make_mock_connector()
    # no stored paths (records of an older build): the path is read from the id or the link
    tx = MagicMock(get_nodes_by_filters=AsyncMock(return_value=nodes), get_record_group_by_external_id=AsyncMock(return_value=None))

    @asynccontextmanager
    async def transaction(*_: object, **__: object) -> AsyncIterator[MagicMock]:
        yield tx

    c.data_store_provider = MagicMock(transaction=transaction)
    repos = ReposSync(c)
    repos._fetch_code_file_timestamps_batch = AsyncMock(return_value={})
    await repos._run_code_file_timestamp_backfill(_PROJECT_ID)
    return {p for call_ in repos._fetch_code_file_timestamps_batch.await_args_list for p in call_.args[1]}


async def test_backfill_reads_a_raw_id_without_unquote() -> None:
    base = f"/{_PROJECT_PATH}/-/blob"
    paths = await _backfill_paths([
        # Written by an older incremental: raw id and a raw, unencoded link.
        {"id": "r1", "externalRecordId": f"{base}/HEAD/x%20y.md", "recordName": "x%20y.md",
         "webUrl": f"https://gitlab.com{base}/{_TO_SHA}/x%20y.md"},
        # Written by an older walk: GitLab's encoded id and link (a literal "%" is "%25").
        {"id": "r2", "externalRecordId": f"{base}/HEAD/a%2520b.md", "recordName": "a%20b.md",
         "webUrl": f"https://gitlab.com{base}/{_TO_SHA}/a%2520b.md"},
        {"id": "r3", "externalRecordId": f"{base}/HEAD/User%20Guide.md", "recordName": "User Guide.md",
         "webUrl": f"https://gitlab.com{base}/{_TO_SHA}/User%20Guide.md"},
        # Written by this build: raw id.
        {"id": "r4", "externalRecordId": f"{base}/HEAD/docs/My Notes.md", "recordName": "My Notes.md",
         "webUrl": f"https://gitlab.com{base}/{_TO_SHA}/docs/My%20Notes.md"},
    ])
    assert paths == {"x%20y.md", "a%20b.md", "User Guide.md", "docs/My Notes.md"}
