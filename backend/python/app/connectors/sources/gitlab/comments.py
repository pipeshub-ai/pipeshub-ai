"""
Comment block building for the GitLab connector.

Responsibilities:
- ``build_comment_blocks``: build BlockGroups from issue notes.
- ``build_merge_request_comment_blocks``: build BlockGroups from MR notes + file-change diffs.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from app.connectors.core.base.data_processor.pr_links import link_changed_files
from app.connectors.core.base.error.stream_errors import raise_for_stream_fetch
from app.models.entities import Record
from app.models.blocks import (
    BlockComment,
    BlockGroup,
    DataFormat,
    FileChangeMetadata,
    GroupSubType,
    GroupType,
)
from app.modules.parsers.code_parser.secret_scan import redact_secrets
from app.utils.markdown_code import fenced_code
from app.utils.time_conversion import string_to_datetime

from .common.utils import parse_item_id_from_url
from .models import GitlabLiterals, RecordUpdate
from .repos import _code_blob_web_path

# The names of omitted files listed in a merge request's text, in bytes; the rest are only counted.
MR_OMITTED_NAMES_TEXT_BYTES = 100_000

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.connector import GitLabConnector


def is_internal_note(note: object) -> bool:
    """Internal notes are for Planner and up. GitLab before 15.0 calls the flag ``confidential``."""
    return getattr(note, "internal", False) is True or getattr(note, "confidential", False) is True


def is_system_note(note: object) -> bool:
    """GitLab hides cross-references a reader cannot see; the connector reads as one account, so none are kept."""
    return getattr(note, "system", False) is True


def _file_change_metadata(file_change: dict) -> FileChangeMetadata:
    """The link a merge request keeps to a file it changed, from one entry of GitLab's diff list."""
    path = file_change.get("new_path", "")
    old_path = file_change.get("old_path", "")
    renamed = file_change.get("renamed_file", False)
    return FileChangeMetadata(
        path=path,
        previous_path=old_path if renamed and old_path and old_path != path else None,
        status=("added" if file_change.get("new_file", False) else "removed" if file_change.get("deleted_file", False)
                else "renamed" if renamed else "modified"),
    )


class CommentsHelper:
    """Comment block building for ``GitLabConnector``."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger

    # ------------------------------------------------------------------
    # Issue comments
    # ------------------------------------------------------------------

    async def build_comment_blocks(
        self, issue_url: str, parent_index: int, record: Record
    ) -> tuple[list[BlockGroup], list[RecordUpdate]]:
        """Build BlockGroups from an issue's notes."""
        c = self.c
        issue_number = parse_item_id_from_url(issue_url)
        project_id = record.external_record_group_id.split("-")[0]

        comments_res = await c.runtime.ds_call(
            c.data_source.list_issue_notes,
            project_id=int(project_id), issue_iid=issue_number, get_all=True,
        )
        if not comments_res.success:
            raise_for_stream_fetch(
                success=comments_res.success,
                has_payload=bool(comments_res.data),
                connector=c.display_name,
                status=comments_res.status_code,
                message=comments_res.error,
            )

        block_groups: list[BlockGroup] = []
        list_remaining_records: list[RecordUpdate] = []
        block_group_number = parent_index + 1
        comments = comments_res.data or []
        base_project_url = f"{c._gitlab_base_url}/api/v4/projects/{project_id}"

        for comment in comments:
            # The issue's readers include Guests; an internal note is not theirs to read.
            if is_internal_note(comment) or is_system_note(comment):
                continue
            raw_markdown_content: str = getattr(comment, "body", "") or ""
            child_records, remaining_records = await c.attachments.make_child_records_of_attachments(
                markdown_raw=raw_markdown_content, record=record
            )
            list_remaining_records.extend(remaining_records)
            markdown_content_with_images_base64 = await c.attachments.embed_images_as_base64(
                raw_markdown_content, base_project_url
            )
            comment_author = getattr(comment, "author", {}) or {}
            comment_username = comment_author.get("username")
            if comment_username:
                comment_name = f"Comment by {comment_username} on issue {issue_number}"
            else:
                comment_name = f"Comment on issue {issue_number}"

            bg = BlockGroup(
                index=block_group_number,
                parent_index=parent_index,
                name=comment_name,
                type=GroupType.TEXT_SECTION.value,
                format=DataFormat.MARKDOWN.value,
                sub_type=GroupSubType.COMMENT.value,
                data=markdown_content_with_images_base64,
                weburl=issue_url,
                requires_processing=True,
                children_records=child_records,
            )
            block_group_number += 1
            block_groups.append(bg)

        return block_groups, list_remaining_records

    # ------------------------------------------------------------------
    # MR comments
    # ------------------------------------------------------------------

    async def build_merge_request_comment_blocks(
        self, mr_url: str, parent_index: int, record: Record
    ) -> tuple[list[BlockGroup], list[RecordUpdate]]:
        """Build BlockGroups from MR notes and per-file code diffs."""
        c = self.c
        mr_number = parse_item_id_from_url(mr_url)
        project_id = record.external_record_group_id.split("-")[0]

        comments_res = await c.runtime.ds_call(
            c.data_source.list_merge_request_notes,
            project_id=int(project_id), mr_iid=mr_number, get_all=True,
        )
        if not comments_res.success:
            raise_for_stream_fetch(
                success=comments_res.success,
                has_payload=bool(comments_res.data),
                connector=c.display_name,
                status=comments_res.status_code,
                message=comments_res.error,
            )

        block_groups: list[BlockGroup] = []
        block_group_number = parent_index + 1
        comments = comments_res.data or []
        list_remaining_attachments: list[RecordUpdate] = []
        map_file_r_comments: dict[str, list[BlockComment]] = {}
        base_project_url = f"{c._gitlab_base_url}/api/v4/projects/{project_id}"

        for comment in comments:
            if is_system_note(comment):
                continue
            is_review_comment = getattr(comment, "position", None)

            if is_review_comment:
                raw_markdown_content: str = getattr(comment, "body", "") or ""
                markdown_content_with_images_base64 = await c.attachments.embed_images_as_base64(
                    raw_markdown_content, base_project_url
                )
                comment_attachments, remaining_attachments = await c.attachments.make_block_comment_of_attachments(
                    markdown_raw=raw_markdown_content, record=record
                )
                list_remaining_attachments.extend(remaining_attachments)
                position = getattr(comment, "position", {})
                file_path = position.get("new_path")
                comment_modified_date = getattr(comment, GitlabLiterals.UPDATED_AT.value, "")
                comment_created_date = getattr(comment, "created_at", "")
                block_comment = BlockComment(
                    text=markdown_content_with_images_base64,
                    format=DataFormat.MARKDOWN.value,
                    updated_at=string_to_datetime(comment_modified_date),
                    created_at=string_to_datetime(comment_created_date),
                    attachments=comment_attachments,
                )
                if file_path:
                    map_file_r_comments.setdefault(file_path, []).append(block_comment)
            else:
                raw_markdown_content = getattr(comment, "body", "") or ""
                markdown_content_with_images_base64 = await c.attachments.embed_images_as_base64(
                    raw_markdown_content, base_project_url
                )
                child_records, remaining_attachments = await c.attachments.make_child_records_of_attachments(
                    markdown_raw=raw_markdown_content, record=record
                )
                list_remaining_attachments.extend(remaining_attachments)
                comment_author = getattr(comment, "author", {})
                comment_username = comment_author.get("username")

                if comment_username:
                    comment_name = f"Comment by {comment_username} on merge request {mr_number}"
                else:
                    comment_name = f"Comment on merge request {mr_number}"

                comment_modified_date = getattr(comment, GitlabLiterals.UPDATED_AT.value, "")
                source_modified_date = string_to_datetime(comment_modified_date)
                bg = BlockGroup(
                    index=block_group_number,
                    parent_index=parent_index,
                    name=comment_name,
                    type=GroupType.TEXT_SECTION.value,
                    format=DataFormat.MARKDOWN.value,
                    sub_type=GroupSubType.COMMENT.value,
                    data=markdown_content_with_images_base64,
                    weburl=mr_url,
                    source_modified_date=source_modified_date,
                    requires_processing=True,
                    children_records=child_records,
                )
                block_group_number += 1
                block_groups.append(bg)

        # File diff blocks
        # Set once this stream stops waiting (done, timed out or cancelled), so the worker requests no further page.
        gave_up = threading.Event()
        try:
            file_changes_res = await c.runtime.ds_call(
                c.data_source.list_merge_request_diffs,
                project_id=int(project_id), mr_iid=mr_number, cancelled=gave_up.is_set,
            )
        finally:
            gave_up.set()
        if not file_changes_res.success:
            raise_for_stream_fetch(
                success=file_changes_res.success,
                has_payload=bool(file_changes_res.data),
                connector=c.display_name,
                status=file_changes_res.status_code,
                message=file_changes_res.error,
            )

        file_changes = file_changes_res.data or {}
        changes = file_changes.get("changes", [])
        omitted_files: list[dict] = [fc for fc in changes if fc.get("omitted")]

        for file_change in changes:
            if file_change.get("omitted"):
                continue
            file_path = file_change.get("new_path", "")
            old_path = file_change.get("old_path", "")
            diff_content = file_change.get("diff", "") or ""
            is_new_file = file_change.get("new_file", False)
            is_deleted_file = file_change.get("deleted_file", False)
            is_renamed_file = file_change.get("renamed_file", False)
            is_generated_file = file_change.get("generated_file", False)
            is_truncated_diff = file_change.get("too_large", False)
            is_collapsed_diff = file_change.get("collapsed", False)
            a_mode = file_change.get("a_mode")
            b_mode = file_change.get("b_mode")

            # A file with no diff is named, not fetched. GitLab empties the diff
            # when it is ``too_large`` or ``collapsed``; with both flags false, a
            # rename, a mode change or a new empty file changed no text. GitLab
            # before 18.4 sends neither flag, so its empty diff counts as pruned.
            flags_known = "too_large" in file_change and "collapsed" in file_change
            # GitLab reports mode "0" for the missing side of a new or deleted
            # file, so only a file present on both sides can change mode.
            mode_changed = bool(
                not is_new_file and not is_deleted_file and a_mode and b_mode and a_mode != b_mode
            )
            pruned = is_truncated_diff or is_collapsed_diff or not flags_known
            nothing_to_show = not pruned and (is_renamed_file or mode_changed or is_new_file)

            if is_generated_file:
                data_parts = ["[Generated file]"]
            elif is_new_file:
                data_parts = ["[New file]"]
            elif is_deleted_file:
                data_parts = ["[Deleted file]"]
            else:
                data_parts = ["Existing file"]
            # Name the old path, so a search for it still finds the merge
            # request that moved the file.
            if is_renamed_file and old_path and old_path != file_path:
                data_parts.append(f"Renamed from {old_path}.")
            if mode_changed:
                data_parts.append(f"File mode changed from {a_mode} to {b_mode}.")
            if diff_content:
                # Bare, a diff is read as markdown: removed lines become list
                # items, and indented context lines code blocks or headings.
                data_parts.append(f"Diff content\n\n{fenced_code(diff_content, 'diff')}")
            elif not nothing_to_show:
                data_parts.append("Diff content\n\n(no textual diff available)")
            data = "\n\n".join(data_parts)
            if is_truncated_diff:
                data = data + "\n\n[TRUNCATED] Diff"
            data = redact_secrets(data).text

            file_comments = map_file_r_comments.get(file_path, [])
            comments_list = [file_comments] if file_comments else []
            bg_n = BlockGroup(
                index=block_group_number,
                name=f"block for file {file_path}",
                type=GroupType.FULL_CODE_PATCH,
                format=DataFormat.MARKDOWN,
                sub_type=GroupSubType.PR_FILE_CHANGE,
                data=data,
                comments=comments_list,
                requires_processing=True,
                # GitLab gives no line counts: they stay unknown.
                file_change_metadata=_file_change_metadata(file_change),
            )
            block_groups.append(bg_n)
            block_group_number += 1

        if file_changes.get("truncated"):
            omitted_count = max(int(file_changes.get("omitted_count") or 0), len(omitted_files))
            exact = bool(file_changes.get("omitted_exact", True))
            head = (f"Diff not indexed: {omitted_count} more files." if exact
                    else f"Diff not indexed: at least {omitted_count} files.")
            lines = [f"{head} The diff of this merge request was cut to its first files; "
                     f"these files changed but their diff is not here."]
            # Names are listed up to a byte budget, then only counted, so the record stays bounded.
            shown, used = 0, 0
            for fc in omitted_files:
                line = f"- {fc.get('new_path') or fc.get('old_path') or ''}"
                used += len(line.encode("utf-8")) + 1
                if used > MR_OMITTED_NAMES_TEXT_BYTES:
                    break
                lines.append(line)
                shown += 1
            if omitted_count > shown:
                lines.append(f"... and {omitted_count - shown} more files." if exact
                             else f"... and {omitted_count - shown} or more files.")
            # A review comment on a file left out of the diff stays with the merge request, here, also for files
            # past the named ones.
            kept_paths = {fc.get("new_path", "") for fc in changes if not fc.get("omitted")}
            omitted_comments = [cs for path, cs in map_file_r_comments.items() if cs and path not in kept_paths]
            block_groups.append(BlockGroup(
                index=block_group_number,
                name="files not indexed",
                type=GroupType.TEXT_SECTION.value,
                format=DataFormat.MARKDOWN.value,
                sub_type=GroupSubType.CONTENT.value,
                data=redact_secrets("\n".join(lines)).text,
                comments=omitted_comments,
                requires_processing=True,
            ))
            block_group_number += 1

        # The path the code walk built the code-file ids on, never one read off the MR's URL: a self-hosted
        # instance under a path prefix, or an http/https mismatch, would name another project.
        try:
            project_path = await c.repos.synced_project_path(int(project_id))
        except Exception:
            self.logger.warning("No code checkpoint readable for project %s; MR %s not linked to its files",
                                project_id, mr_url, exc_info=True)
        else:
            if project_path:
                await link_changed_files(c.data_entities_processor, record, block_groups,
                                         lambda path: _code_blob_web_path(project_path, path),
                                         also_changed=[_file_change_metadata(fc) for fc in omitted_files])
            elif omitted_files or any(g.file_change_metadata for g in block_groups):
                self.logger.info("Project %s has no code walked yet; MR %s not linked to the files it changed",
                                 project_id, mr_url)
        return block_groups, list_remaining_attachments
