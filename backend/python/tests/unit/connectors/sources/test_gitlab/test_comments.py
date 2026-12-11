"""Unit tests for gitlab CommentsHelper.

Covers:
- build_comment_blocks: success, API failure, system vs regular comments
- build_merge_request_comment_blocks: review comments, system note labeling,
  file change blocks, API failures
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.pr_links import Linked
from app.connectors.sources.gitlab.comments import CommentsHelper

from .conftest import make_mock_connector, failed_res

pytestmark = pytest.mark.anyio


def _make_record(project_id: str = "42") -> MagicMock:
    r = MagicMock()
    r.id = "rec-1"
    r.record_name = "Test Issue"
    r.external_record_group_id = f"{project_id}-work-items"
    r.weburl = "https://gitlab.com/ns/proj/-/issues/7"
    return r


def _make_note(body: str = "A comment", username: str = "alice", system: bool = False) -> MagicMock:
    note = MagicMock()
    note.body = body
    note.author = {"username": username}
    note.system = system
    note.position = None
    note.updated_at = "2024-01-01T00:00:00Z"
    note.created_at = "2024-01-01T00:00:00Z"
    return note


def _make_review_note(body: str = "Review", file_path: str = "src/a.py") -> MagicMock:
    note = MagicMock()
    note.body = body
    note.system = False
    note.position = {"new_path": file_path}
    note.updated_at = "2024-01-01T00:00:00Z"
    note.created_at = "2024-01-01T00:00:00Z"
    return note


def _ok_res(data: object) -> MagicMock:
    res = MagicMock()
    res.success = True
    res.data = data
    res.error = None
    return res


# ===========================================================================
# build_comment_blocks
# ===========================================================================


class TestBuildCommentBlocks:
    def _make_comments_helper(self) -> tuple[MagicMock, CommentsHelper]:
        c = make_mock_connector()
        c.attachments = MagicMock()
        c.attachments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.attachments.embed_images_as_base64 = AsyncMock(return_value="text")
        helper = CommentsHelper(c)
        return c, helper

    async def test_empty_notes_returns_empty_blocks(self) -> None:
        c, helper = self._make_comments_helper()
        c.runtime.ds_call = AsyncMock(return_value=_ok_res([]))
        record = _make_record()

        blocks, remaining = await helper.build_comment_blocks(
            "https://gitlab.com/ns/proj/-/issues/7", 0, record
        )
        assert blocks == []
        assert remaining == []

    async def test_single_note_creates_one_block_group(self) -> None:
        c, helper = self._make_comments_helper()
        note = _make_note("Hello!")
        c.runtime.ds_call = AsyncMock(return_value=_ok_res([note]))
        record = _make_record()

        blocks, _ = await helper.build_comment_blocks(
            "https://gitlab.com/ns/proj/-/issues/7", 0, record
        )
        assert len(blocks) == 1
        assert "alice" in blocks[0].name

    async def test_system_note_on_an_issue_is_dropped(self) -> None:
        c, helper = self._make_comments_helper()
        notes = [_make_note("mentioned in issue secret/vault#3", "gitlab", system=True), _make_note("real", "bob")]
        c.runtime.ds_call = AsyncMock(return_value=_ok_res(notes))

        blocks, _ = await helper.build_comment_blocks("https://gitlab.com/ns/proj/-/issues/7", 0, _make_record())
        assert [b.name for b in blocks] == ["Comment by bob on issue 7"]

    async def test_api_failure_raises_exception(self) -> None:
        c, helper = self._make_comments_helper()
        c.runtime.ds_call = AsyncMock(
            return_value=failed_res("forbidden", status_code=HttpStatusCode.FORBIDDEN.value)
        )
        record = _make_record()

        with pytest.raises(HTTPException) as exc_info:
            await helper.build_comment_blocks(
                "https://gitlab.com/ns/proj/-/issues/7", 0, record
            )
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    async def test_multiple_notes_creates_multiple_block_groups(self) -> None:
        c, helper = self._make_comments_helper()
        notes = [_make_note(f"Comment {i}", f"user{i}") for i in range(3)]
        c.runtime.ds_call = AsyncMock(return_value=_ok_res(notes))
        record = _make_record()

        blocks, _ = await helper.build_comment_blocks(
            "https://gitlab.com/ns/proj/-/issues/7", 0, record
        )
        assert len(blocks) == 3

    async def test_work_items_url_parses_correctly(self) -> None:
        """work_items URL format (newer GitLab) must parse the same as classic issues URL."""
        c, helper = self._make_comments_helper()
        note = _make_note("via work_items URL")
        c.runtime.ds_call = AsyncMock(return_value=_ok_res([note]))
        record = _make_record()

        blocks, _ = await helper.build_comment_blocks(
            "https://gitlab.com/ns/proj/-/work_items/7", 0, record
        )
        assert len(blocks) == 1


# ===========================================================================
# build_merge_request_comment_blocks
# ===========================================================================


class TestBuildMergeRequestCommentBlocks:
    def _make_mr_helper(self) -> tuple[MagicMock, CommentsHelper]:
        c = make_mock_connector()
        c.attachments = MagicMock()
        c.attachments.embed_images_as_base64 = AsyncMock(return_value="text")
        c.attachments.make_block_comment_of_attachments = AsyncMock(return_value=([], []))
        c.attachments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        helper = CommentsHelper(c)
        return c, helper

    def _make_file_change(self, path: str = "src/a.py", is_new: bool = False) -> dict:
        return {
            "new_path": path,
            "diff": "@@diff@@",
            "new_file": is_new,
            "deleted_file": False,
            "generated_file": False,
            "too_large": False,
        }

    async def test_mr_api_failure_raises(self) -> None:
        c, helper = self._make_mr_helper()
        c.runtime.ds_call = AsyncMock(
            return_value=failed_res("error", status_code=HttpStatusCode.UNAUTHORIZED.value)
        )
        record = _make_record()

        # A revoked token must not read as "deleted" — 409 tells the user to reconnect.
        with pytest.raises(HTTPException) as exc_info:
            await helper.build_merge_request_comment_blocks(
                "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
            )
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value

    async def test_system_note_is_dropped_and_comment_kept(self) -> None:
        c, helper = self._make_mr_helper()
        sys_note = _make_note("mentioned in issue secret/vault#3", "gitlab", system=True)
        comment = _make_note("looks good", "bob")
        c.runtime.ds_call = AsyncMock(side_effect=[_ok_res([sys_note, comment]), _ok_res({"changes": []})])

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record()
        )
        assert [b.name for b in blocks] == ["Comment by bob on merge request 1"]
        assert "secret/vault" not in blocks[0].data

    async def test_file_change_block_created_for_each_file(self) -> None:
        c, helper = self._make_mr_helper()
        file_changes_res = _ok_res({"changes": [self._make_file_change("a.py"), self._make_file_change("b.py")]})

        c.runtime.ds_call = AsyncMock(
            side_effect=[
                _ok_res([]),  # notes
                file_changes_res,
            ]
        )
        record = _make_record()

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
        )
        assert len(blocks) == 2

    async def test_review_comment_not_added_as_standalone_block(self) -> None:
        c, helper = self._make_mr_helper()
        review = _make_review_note("inline comment", "src/a.py")
        file_changes_res = _ok_res({"changes": []})

        c.runtime.ds_call = AsyncMock(
            side_effect=[_ok_res([review]), file_changes_res]
        )
        record = _make_record()

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
        )
        # Review comments are attached to file blocks, not standalone
        assert all("Review" not in b.name for b in blocks)


# ===========================================================================
# build_comment_blocks — username fallback
# ===========================================================================


class TestCommentUsernameAndFallback:
    def _make_comments_helper(self):
        c = make_mock_connector()
        c.attachments = MagicMock()
        c.attachments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.attachments.embed_images_as_base64 = AsyncMock(return_value="text")
        return c, CommentsHelper(c)

    async def test_username_present_in_comment_name(self) -> None:
        """Comment with username → name includes username."""
        c, helper = self._make_comments_helper()
        note = _make_note("Hello", username="bob")
        c.runtime.ds_call = AsyncMock(return_value=_ok_res([note]))
        record = _make_record()

        blocks, _ = await helper.build_comment_blocks(
            "https://gitlab.com/ns/proj/-/issues/7", 0, record
        )
        assert "bob" in blocks[0].name

    async def test_missing_username_uses_fallback_name(self) -> None:
        """Comment without username → generic name used (no crash)."""
        c, helper = self._make_comments_helper()
        note = _make_note("Anonymous comment", username="")
        note.author = {}  # No username key
        c.runtime.ds_call = AsyncMock(return_value=_ok_res([note]))
        record = _make_record()

        blocks, _ = await helper.build_comment_blocks(
            "https://gitlab.com/ns/proj/-/issues/7", 0, record
        )
        assert len(blocks) == 1
        assert "Comment on issue" in blocks[0].name


# ===========================================================================
# build_merge_request_comment_blocks — additional paths
# ===========================================================================


class TestMrCommentAdditionalPaths:
    def _make_mr_helper(self):
        c = make_mock_connector()
        c.attachments = MagicMock()
        c.attachments.embed_images_as_base64 = AsyncMock(return_value="text")
        c.attachments.make_block_comment_of_attachments = AsyncMock(return_value=([], []))
        c.attachments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        return c, CommentsHelper(c)

    async def test_list_merge_request_diffs_failure_raises(self) -> None:
        """When list_merge_request_changes fails, exception is raised."""
        c, helper = self._make_mr_helper()
        notes_res = _ok_res([])  # empty notes
        changes_fail = failed_res("forbidden", status_code=HttpStatusCode.FORBIDDEN.value)
        c.runtime.ds_call = AsyncMock(side_effect=[notes_res, changes_fail])
        record = _make_record()

        with pytest.raises(HTTPException) as exc_info:
            await helper.build_merge_request_comment_blocks(
                "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
            )
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    async def test_file_with_a_diff_is_built_without_a_content_fetch(self) -> None:
        """A file with a diff is never fetched, so a broken contents API cannot drop it."""
        c, helper = self._make_mr_helper()
        file_change = {
            "new_path": "src/a.py",
            "diff": "@@diff@@",
            "new_file": False,
            "deleted_file": False,
            "generated_file": False,
            "too_large": False,
        }
        notes_res = _ok_res([])
        changes_res = _ok_res({"changes": [file_change]})
        content_fail = MagicMock(success=False, data=None, error="not found")

        c.runtime.ds_call = AsyncMock(side_effect=[notes_res, changes_res, content_fail])
        record = _make_record()

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
        )
        assert len(blocks) == 1
        assert c.runtime.ds_call.await_count == 2

    async def test_deleted_file_label_in_block_data(self) -> None:
        """Deleted file produces '[Deleted file]' label in block data."""
        c, helper = self._make_mr_helper()
        file_change = {
            "new_path": "src/removed.py",
            "diff": "@@diff@@",
            "new_file": False,
            "deleted_file": True,
            "generated_file": False,
            "too_large": False,
        }
        notes_res = _ok_res([])
        changes_res = _ok_res({"changes": [file_change]})
        c.runtime.ds_call = AsyncMock(side_effect=[notes_res, changes_res])
        record = _make_record()

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
        )
        assert len(blocks) == 1
        assert "[Deleted file]" in blocks[0].data

    async def test_truncated_diff_appends_label(self) -> None:
        """too_large=True appends [TRUNCATED] Diff to data."""
        c, helper = self._make_mr_helper()
        file_change = {
            "new_path": "src/big.py",
            "diff": "@@diff@@",
            "new_file": False,
            "deleted_file": False,
            "generated_file": False,
            "too_large": True,
        }
        notes_res = _ok_res([])
        changes_res = _ok_res({"changes": [file_change]})
        c.runtime.ds_call = AsyncMock(side_effect=[notes_res, changes_res])
        record = _make_record()

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
        )
        assert len(blocks) == 1
        assert "[TRUNCATED]" in blocks[0].data

    async def test_generated_file_label_in_block_data(self) -> None:
        """generated_file=True produces '[Generated file]' label."""
        c, helper = self._make_mr_helper()
        file_change = {
            "new_path": "src/generated.py",
            "diff": "@@diff@@",
            "new_file": False,
            "deleted_file": False,
            "generated_file": True,
            "too_large": False,
        }
        notes_res = _ok_res([])
        changes_res = _ok_res({"changes": [file_change]})
        c.runtime.ds_call = AsyncMock(side_effect=[notes_res, changes_res])
        record = _make_record()

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
        )
        assert len(blocks) == 1
        assert "[Generated file]" in blocks[0].data

    async def test_new_file_label_in_block_data(self) -> None:
        """new_file=True produces '[New file]' label."""
        c, helper = self._make_mr_helper()
        file_change = {
            "new_path": "src/newfile.py",
            "diff": "@@diff@@",
            "new_file": True,
            "deleted_file": False,
            "generated_file": False,
            "too_large": False,
        }
        notes_res = _ok_res([])
        changes_res = _ok_res({"changes": [file_change]})
        c.runtime.ds_call = AsyncMock(side_effect=[notes_res, changes_res])
        record = _make_record()

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, record
        )
        assert len(blocks) == 1
        assert "[New file]" in blocks[0].data

    async def test_secrets_in_a_diff_are_redacted(self) -> None:
        c, helper = self._make_mr_helper()
        key = "AKIAIOSFODNN7EXAMPLA"
        base = {"deleted_file": False, "generated_file": False, "renamed_file": False, "collapsed": False}
        changes = [
            {**base, "new_path": "cfg.py", "diff": f"+AWS_KEY = '{key}'", "new_file": True, "too_large": False},
        ]
        c.runtime.ds_call = AsyncMock(side_effect=[_ok_res([]), _ok_res({"changes": changes})])

        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record()
        )
        text = "".join(b.data for b in blocks)
        assert key not in text
        assert text.count("«REDACTED:aws-access-key»") == 1


# ===========================================================================
# build_merge_request_comment_blocks — what a changed file's group holds
# ===========================================================================


def _change(path: str = "src/a.py", diff: str = "@@ -1 +1 @@\n-a\n+b", **flags: object) -> dict:
    return {
        "new_path": path,
        "old_path": flags.pop("old_path", path),
        "diff": diff,
        "new_file": False,
        "deleted_file": False,
        "renamed_file": False,
        "generated_file": False,
        "too_large": False,
        "collapsed": False,
        "a_mode": "100644",
        "b_mode": "100644",
        **flags,
    }


class TestMrFileChangeContent:
    """A changed file's group holds its diff, never the whole file.

    A file GitLab gives no diff for says so and is not fetched: any call other
    than the notes and changes listings fails the test.
    """

    def _run(self, changes: list[dict], **payload: object) -> tuple[MagicMock, CommentsHelper, list[tuple[str, dict]]]:
        c = make_mock_connector()
        c.attachments = MagicMock()
        c.attachments.embed_images_as_base64 = AsyncMock(return_value="text")
        c.attachments.make_block_comment_of_attachments = AsyncMock(return_value=([], []))
        c.attachments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        ds = c.data_source
        calls: list[tuple[str, dict]] = []

        async def ds_call(fn: object, **kwargs: object) -> MagicMock:
            if fn is ds.list_merge_request_notes:
                calls.append(("notes", kwargs))
                return _ok_res([])
            if fn is ds.list_merge_request_diffs:
                calls.append(("changes", kwargs))
                return _ok_res({"sha": "abc", "changes": changes, **payload})
            raise AssertionError(f"unexpected call {fn}")

        c.runtime.ds_call = AsyncMock(side_effect=ds_call)
        return c, CommentsHelper(c), calls

    async def _groups(self, helper: CommentsHelper) -> dict[str, str]:
        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record()
        )
        return {b.name.removeprefix("block for file "): b.data for b in blocks}

    async def test_file_with_a_diff_is_not_fetched_or_inlined(self) -> None:
        _, helper, calls = self._run([_change("src/a.py")])

        groups = await self._groups(helper)

        assert groups["src/a.py"] == "Existing file\n\nDiff content\n\n```diff\n@@ -1 +1 @@\n-a\n+b\n```"
        assert [name for name, _ in calls] == ["notes", "changes"]

    async def test_new_file_with_a_diff_is_not_fetched(self) -> None:
        _, helper, calls = self._run([_change("src/new.py", diff="@@ -0,0 +1 @@\n+x", new_file=True, a_mode="0")])

        groups = await self._groups(helper)

        assert groups["src/new.py"] == "[New file]\n\nDiff content\n\n```diff\n@@ -0,0 +1 @@\n+x\n```"
        assert "file" not in [name for name, _ in calls]

    async def test_file_without_a_diff_is_named_and_not_fetched(self) -> None:
        changes = [_change("a.py"), _change("package-lock.json", diff="", too_large=True),
                   _change("collapsed.py", diff="", collapsed=True), _change("empty.py", diff="")]
        _, helper, calls = self._run(changes)

        groups = await self._groups(helper)

        assert [name for name, _ in calls] == ["notes", "changes"]
        no_diff = "Existing file\n\nDiff content\n\n(no textual diff available)"
        assert groups["package-lock.json"] == no_diff + "\n\n[TRUNCATED] Diff"
        assert groups["collapsed.py"] == no_diff
        assert groups["empty.py"] == no_diff
        assert all("Full file content" not in g for g in groups.values())

    async def test_deleted_file_without_a_diff_is_not_fetched(self) -> None:
        _, helper, calls = self._run([_change("gone.py", diff="", deleted_file=True, too_large=True, b_mode="0")])

        groups = await self._groups(helper)

        assert "file" not in [name for name, _ in calls]
        assert groups["gone.py"].startswith("[Deleted file]")

    async def test_pure_rename_is_not_fetched_and_names_its_old_path(self) -> None:
        _, helper, calls = self._run([_change("src/new_name.py", diff="", renamed_file=True, old_path="src/old.py")])

        groups = await self._groups(helper)

        assert groups["src/new_name.py"] == "Existing file\n\nRenamed from src/old.py."
        assert "file" not in [name for name, _ in calls]

    async def test_rename_with_a_diff_names_its_old_path_beside_the_diff(self) -> None:
        _, helper, _ = self._run([_change("b.py", renamed_file=True, old_path="a.py")])

        groups = await self._groups(helper)

        assert groups["b.py"] == "Existing file\n\nRenamed from a.py.\n\nDiff content\n\n```diff\n@@ -1 +1 @@\n-a\n+b\n```"

    async def test_too_large_rename_names_its_old_path_and_is_not_fetched(self) -> None:
        _, helper, calls = self._run([_change("b.py", diff="", renamed_file=True, old_path="a.py", too_large=True)])

        groups = await self._groups(helper)

        assert groups["b.py"] == (
            "Existing file\n\nRenamed from a.py.\n\nDiff content\n\n(no textual diff available)\n\n[TRUNCATED] Diff"
        )
        assert "file" not in [name for name, _ in calls]

    async def test_mode_change_without_a_diff_is_not_fetched(self) -> None:
        _, helper, calls = self._run([_change("run.sh", diff="", b_mode="100755")])

        groups = await self._groups(helper)

        assert groups["run.sh"] == "Existing file\n\nFile mode changed from 100644 to 100755."
        assert "file" not in [name for name, _ in calls]

    async def test_new_empty_file_is_not_fetched(self) -> None:
        _, helper, calls = self._run([_change("__init__.py", diff="", new_file=True, a_mode="0")])

        groups = await self._groups(helper)

        assert groups["__init__.py"] == "[New file]"
        assert "file" not in [name for name, _ in calls]

    async def test_empty_diff_without_the_size_flags_says_there_is_no_diff(self) -> None:
        # GitLab before 18.4 sends neither ``too_large`` nor ``collapsed`` but
        # still empties a diff over its limit, so an empty diff cannot be
        # read as "no text changed", even for a new file or a rename.
        changes = [_change("src/new.py", diff="", new_file=True, a_mode="0"),
                   _change("src/b.py", diff="", renamed_file=True, old_path="src/a.py"),
                   _change("run.sh", diff="", b_mode="100755")]
        for change in changes:
            del change["too_large"], change["collapsed"]
        _, helper, calls = self._run(changes)

        groups = await self._groups(helper)

        assert [name for name, _ in calls] == ["notes", "changes"]
        assert all(g.endswith("Diff content\n\n(no textual diff available)") for g in groups.values())
        assert "Renamed from src/a.py." in groups["src/b.py"]

    async def test_each_file_group_says_what_changed_as_data_beside_its_markdown(self) -> None:
        """Path, previous path and status in GitHub's words; GitLab gives no line counts (None)."""
        _, helper, _ = self._run([
            _change("src/a.py"),
            _change("src/new.py", diff="@@ -0,0 +1 @@\n+x", new_file=True),
            _change("src/gone.py", diff="@@ -1 +0,0 @@\n-x", deleted_file=True),
            _change("src/moved.py", old_path="src/old.py", renamed_file=True),
        ])
        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record())
        meta = {b.name.removeprefix("block for file "): b.file_change_metadata for b in blocks if b.file_change_metadata}
        assert {p: (m.status, m.previous_path) for p, m in meta.items()} == {
            "src/a.py": ("modified", None), "src/new.py": ("added", None),
            "src/gone.py": ("removed", None), "src/moved.py": ("renamed", "src/old.py")}
        assert all(m.path == p and m.additions is None and m.deletions is None for p, m in meta.items())
        assert isinstance(next(b for b in blocks if b.file_change_metadata).data, str)

    async def test_omitted_files_are_named_and_still_linked(self) -> None:
        c, helper, _ = self._run([
            _change("src/a.py"),
            {"new_path": "src/b.py", "old_path": "src/b.py", "omitted": True, "new_file": True,
             "deleted_file": False, "renamed_file": False},
            {"new_path": "src/n.py", "old_path": "src/o.py", "omitted": True, "new_file": False,
             "deleted_file": False, "renamed_file": True},
        ], truncated=True, omitted_count=2, omitted_exact=True)
        c.repos.synced_project_path = AsyncMock(return_value="a/b/proj")
        c.data_entities_processor.on_pr_file_changes = AsyncMock(return_value=Linked(3, 0))
        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record())
        assert [b.name for b in blocks if b.file_change_metadata] == ["block for file src/a.py"]
        _, changes, _ = c.data_entities_processor.on_pr_file_changes.await_args.args
        assert [(ch.path, ch.status, ch.previous_path) for ch in changes] == [
            ("src/a.py", "modified", None), ("src/b.py", "added", None), ("src/n.py", "renamed", "src/o.py")]

    async def _not_indexed(self, helper: CommentsHelper) -> str:
        blocks, _ = await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record())
        return next(b.data for b in blocks if b.name == "files not indexed")

    @staticmethod
    def _omitted(n: int, pad: str = "") -> list[dict]:
        return [{"new_path": f"{pad}o{i:05d}.py", "old_path": f"{pad}o{i:05d}.py", "omitted": True,
                 "new_file": False, "deleted_file": False, "renamed_file": False} for i in range(n)]

    async def test_an_exact_omitted_count_is_stated_as_a_number(self) -> None:
        _, helper, _ = self._run(self._omitted(3), truncated=True, omitted_count=10, omitted_exact=True)
        text = await self._not_indexed(helper)
        assert text.startswith("Diff not indexed: 10 more files.")
        assert text.splitlines()[-1] == "... and 7 more files."

    async def test_a_count_that_is_a_lower_bound_says_more_than(self) -> None:
        _, helper, _ = self._run(self._omitted(3), truncated=True, omitted_count=5001, omitted_exact=False)
        text = await self._not_indexed(helper)
        assert text.startswith("Diff not indexed: more than 5001 files.")
        assert "5001 more files" not in text and text.splitlines()[-1] == "... and 4998 or more files."

    async def test_the_listed_names_have_a_byte_budget_and_the_rest_are_counted(self) -> None:
        _, helper, _ = self._run(self._omitted(5000, pad="d/" * 50), truncated=True, omitted_count=5000,
                                 omitted_exact=True)
        text = await self._not_indexed(helper)
        listed = text.count("\n- ")
        assert 0 < listed < 5000 and len(text.encode()) <= 101_000
        assert text.splitlines()[-1] == f"... and {5000 - listed} more files."

    @pytest.mark.parametrize(("extra", "listed"), [(0, 10), (1, 9)])
    async def test_the_name_text_budget_is_inclusive_at_its_edge(self, extra: int, listed: int) -> None:
        """Ten names that fill MR_OMITTED_NAMES_TEXT_BYTES exactly are all listed; one byte more drops the last."""
        from app.connectors.sources.gitlab.comments import MR_OMITTED_NAMES_TEXT_BYTES

        line_bytes = MR_OMITTED_NAMES_TEXT_BYTES // 10            # "- " + path + "\n" per name
        files = self._omitted(10, pad="p" * (line_bytes - len("- o00000.py\n")))
        files[-1]["new_path"] = files[-1]["old_path"] = "q" * extra + files[-1]["new_path"]
        _, helper, _ = self._run(files, truncated=True, omitted_count=10, omitted_exact=True)
        text = await self._not_indexed(helper)
        assert text.count("\n- ") == listed
        assert (text.splitlines()[-1] == "... and 1 more files.") is (listed == 9)

    @pytest.mark.parametrize("mr_url, base_url", [
        ("https://gitlab.com/a/b/proj/-/merge_requests/1", "https://gitlab.com"),          # nested groups
        ("https://git.acme.test/gitlab/a/b/proj/-/merge_requests/1", "https://git.acme.test/gitlab"),  # prefixed
        ("http://gitlab.acme.test/a/b/proj/-/merge_requests/1", "https://gitlab.acme.test"),  # http vs https
    ])
    async def test_code_files_are_named_on_the_path_the_code_walk_used_not_the_url(self, mr_url, base_url) -> None:
        """The project path comes from the code checkpoint (the project's path_with_namespace the walk
        built ids on), so a prefixed or mismatched URL cannot point the edges at another project."""
        c, helper, _ = self._run([_change("src/a.py")])
        c._gitlab_base_url = base_url
        c.repos.synced_project_path = AsyncMock(return_value="a/b/proj")
        c.data_entities_processor.on_pr_file_changes = AsyncMock(return_value=Linked(1, 0))
        record = _make_record()
        await helper.build_merge_request_comment_blocks(mr_url, 0, record)
        c.repos.synced_project_path.assert_awaited_once_with(42)
        pr, changes, external_id = c.data_entities_processor.on_pr_file_changes.await_args.args
        assert pr is record and [ch.path for ch in changes] == ["src/a.py"]
        assert external_id("src/a.py") == "/a/b/proj/-/blob/HEAD/src/a.py", "the id the code-file walk writes"

    async def test_a_project_whose_code_never_synced_links_nothing(self) -> None:
        c, helper, _ = self._run([_change("src/a.py")])
        c.repos.synced_project_path = AsyncMock(return_value=None)
        c.data_entities_processor.on_pr_file_changes = AsyncMock()
        await helper.build_merge_request_comment_blocks(
            "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record())
        c.data_entities_processor.on_pr_file_changes.assert_not_awaited()

    async def test_an_mr_left_unlinked_because_no_code_was_walked_says_so(self, caplog) -> None:
        c, helper, _ = self._run([_change("src/a.py")])
        c.repos.synced_project_path = AsyncMock(return_value=None)
        c.data_entities_processor.on_pr_file_changes = AsyncMock()
        helper.logger = logging.getLogger("test.gitlab.mr-links")
        with caplog.at_level(logging.INFO, logger="test.gitlab.mr-links"):
            await helper.build_merge_request_comment_blocks(
                "https://gitlab.com/ns/proj/-/merge_requests/1", 0, _make_record())
        assert "not linked to the files it changed" in caplog.text
