"""
Merge-request synchronisation for the GitLab connector.

Responsibilities:
- ``fetch_prs_batched``: fetch and batch-process all MRs for a project.
- ``_build_pr_records``: build ``PullRequestRecord`` + attachment records from a batch.
- ``_process_mr_to_pull_request``: map a single GitLab MR to a ``PullRequestRecord``.
- ``build_pull_request_blocks``: stream/index MR content as ``BlocksContainer``.
- Sync checkpoint helpers for merge requests.
- Reindex helpers for tickets and pull requests.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from fastapi import HTTPException

from app.config.constants.arangodb import (
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.record_links import mentions_in
from app.connectors.core.base.error.stream_errors import raise_for_stream_fetch
from app.connectors.core.base.sync_point.sync_point import FailedItems
from app.models.entities import Record, RecordGroupType, RecordType, PullRequestRecord
from app.models.work_state import StateCategory
from app.models.blocks import (
    Block,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockSubType,
    BlockType,
    DataFormat,
    GroupSubType,
    GroupType,
    IndexRange,
)
from app.modules.parsers.code_parser.secret_scan import redact_secrets
from app.utils.time_conversion import datetime_to_epoch_ms, parse_timestamp, string_to_datetime

from app.models.blocks import wire_block_group_parent_children

from .common.utils import parse_item_id_from_url
from .deleted_work_items import listed_iids
from .issues import count_failed_work_item, remove_left
from .item_keys import merge_request_key
from .models import GitlabLiterals, RecordUpdate

# Each commit's title and message in a merge request's record, in UTF-8 bytes, so 250 commits of real text keep it
# under about 3 MB.
# shortcut: JSON escaping grows the cut text: 250 messages of quotes or backslashes reach 3.19 MB, and of control
# characters only (6 bytes each once escaped) 4.19 MB; count escaped bytes if such messages turn up.
MR_COMMIT_MESSAGE_BYTES = 1_000
MR_COMMIT_MESSAGE_CUT = "\n\n[commit message cut: the rest is not indexed]"


def _cut_commit_message(text: str) -> str:
    """The caller redacts first: cutting first could leave half a secret that redaction no longer matches."""
    raw = text.encode("utf-8")
    if len(raw) <= MR_COMMIT_MESSAGE_BYTES:
        return text
    return raw[:MR_COMMIT_MESSAGE_BYTES].decode("utf-8", "ignore") + MR_COMMIT_MESSAGE_CUT


# A draft is an opened merge request; a locked one is still open, its
# discussion frozen. Closed means dropped without merging.
_MR_CATEGORY = {
    "opened": StateCategory.OPEN,
    "locked": StateCategory.OPEN,
    "merged": StateCategory.DONE,
    "closed": StateCategory.CANCELLED,
}

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.connector import GitLabConnector


class MergeRequestsSync:
    """Handles merge-request synchronisation for ``GitLabConnector``."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger

    # ------------------------------------------------------------------
    # Sync entry point
    # ------------------------------------------------------------------

    async def fetch_prs_batched(self, project_id: int) -> None:
        """Fetch and batch-process all MRs for a project using sync checkpoint."""
        c = self.c
        last_sync_time: int | None = await self._get_mr_sync_checkpoint(project_id)
        since_dt = (
            datetime.fromtimestamp(last_sync_time / 1000, tz=timezone.utc)
            if last_sync_time is not None
            else None
        )
        filter_after, filter_before = c.datetime_range_from_sync_filter("modified")
        if filter_after is not None:
            since_dt = filter_after if since_dt is None else max(since_dt, filter_after)
        created_after, created_before = c.datetime_range_from_sync_filter("created")

        prs_res = await c.listing.list(
            c.data_source.list_merge_requests,
            project_id=project_id,
            updated_after=since_dt,
            window_end=filter_before,
            created_after=created_after,
            created_before=created_before,
        )
        if not prs_res.success:
            self.logger.warning("Error fetching merge requests for project %s: %s", project_id, prs_res.error)
            if getattr(prs_res, "status_code", None) == 403:
                c.note_sync_problem(
                    f"the connected account cannot read the merge requests of project {project_id} (it needs "
                    "Reporter or higher, or the feature is private); its content is kept as last synced"
                )
            else:
                c.note_failed_read(f"merge requests of project {project_id}", prs_res)
            return

        all_prs = prs_res.data or []
        self.logger.info("Fetched %s merge requests for project %s; processing in batches", len(all_prs), project_id)

        # Checkpoint advancement is deferred to the end of the sweep — see
        # ``IssuesSync.process_new_records``.
        watermarks: dict[str, int] = {}
        failed = FailedItems()
        inside = await remove_left(c.deleted_merge_requests, project_id, all_prs, watermarks, failed)
        if not await self.store_listed(project_id, inside, watermarks, failed):
            c.note_sync_problem(f"merge requests of project {project_id}: a batch could not be stored")
            return
        if failed.count:
            self.logger.warning(
                "%s merge request(s) in project %s could not be fully synced; the checkpoint "
                "stays before the earliest one so the next sync retries them.",
                failed.count, project_id,
            )
            c.note_sync_problem(f"{failed.count} merge request(s) of project {project_id} could not be synced")
        for group_id, last_sync_time in watermarks.items():
            await c.issues._update_sync_checkpoint(group_id, failed.checkpoint(last_sync_time))

        async def ingest(items: list[Any]) -> bool:
            # An item whose attachments could not be read is left unstored, so the check's next pass tries it again.
            failed = FailedItems()
            try:
                return await self.store_listed(project_id, items, {}, failed, keep_partial=False)
            finally:        # also when the check stops mid-batch: an earlier item's failure is still reported
                if failed.count:
                    c.note_sync_problem(f"{failed.count} merge request(s) of project {project_id} could not be synced")

        c.deletion_checks.schedule(
            c.deleted_merge_requests, project_id, created_after=created_after, created_before=created_before,
            modified_after=filter_after, modified_before=filter_before, ingest=ingest,
            listed=listed_iids(all_prs),
        )

    async def store_listed(
        self, project_id: int, items: list[Any], watermarks: dict[str, int], failed: FailedItems,
        *, keep_partial: bool = True,
    ) -> bool:
        """Build and store merge requests read from GitLab; see ``IssuesSync.store_listed``."""
        c = self.c
        for i in range(0, len(items), c.batch_size):
            batch_records = await self._build_pr_records(items[i : i + c.batch_size], failed, keep_partial=keep_partial)
            if not await c.issues.process_new_records(batch_records, watermarks):
                self.logger.warning(
                    "Merge request batch failed for project %s at offset %s; stopping so the "
                    "checkpoint stays behind the failure instead of skipping past it.",
                    project_id, i,
                )
                return False
            c.deleted_merge_requests.note_stored(project_id, batch_records)
        return True

    # ------------------------------------------------------------------
    # Record building
    # ------------------------------------------------------------------

    async def _build_pr_records(
        self, prs_batch: list[Any], failed: FailedItems | None = None, *, keep_partial: bool = True
    ) -> list[RecordUpdate]:
        """Build PullRequestRecord + attachment records from a batch of GitLab MRs.

        A merge request that cannot be built is counted in ``failed`` so the caller
        keeps the checkpoint before it; the rest of the batch still syncs.
        """
        record_updates_batch: list[RecordUpdate] = []
        attachments_count = 0
        mrs_enabled = self._merge_requests_indexing_enabled()

        for pr in prs_batch:
            try:
                record_update = await self._process_mr_to_pull_request(pr)
            except Exception:  # already logged by the mapper
                count_failed_work_item(failed, pr)
                continue
            if not record_update:
                count_failed_work_item(failed, pr)
                continue
            if not mrs_enabled:
                record_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            record_updates_batch.append(record_update)

            try:
                attachment_records = await self._mr_attachment_records(pr, record_update.record)
            except Exception as e:
                self.logger.warning(
                    "Could not collect attachments of merge request %s in project %s; it will be retried: %s",
                    getattr(pr, "iid", "?"), getattr(pr, "project_id", "?"), e,
                )
                count_failed_work_item(failed, pr)
                if not keep_partial:
                    record_updates_batch.pop()
                continue
            # Attachments follow the parent MR's indexing flag
            if not mrs_enabled:
                for ru in attachment_records:
                    ru.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            record_updates_batch.extend(attachment_records)
            attachments_count += len(attachment_records)

        if attachments_count:
            self.logger.debug("Added %s attachments for merge requests batch", attachments_count)
        return record_updates_batch

    async def _mr_attachment_records(self, pr: object, record: Record) -> list[RecordUpdate]:
        """File records for uploads linked from a merge request's description and its comments."""
        c = self.c
        records: list[RecordUpdate] = []
        markdown_content_raw: str = getattr(pr, "description", "") or ""
        attachments, _ = await c.attachments.parse_gitlab_uploads(markdown_content_raw)
        if attachments:
            records.extend(
                await c.attachments.make_file_records_from_list(attachments=attachments, record=record)
                or []
            )
        records.extend(await c.attachments.make_files_records_from_notes_mr(pr, record) or [])
        return records

    async def _process_mr_to_pull_request(self, pr: Any) -> RecordUpdate | None:
        """Map a single GitLab MR to a PullRequestRecord RecordUpdate."""
        c = self.c
        try:
            existing_record = await c.data_entities_processor.get_record_by_external_id(
                c.connector_id, merge_request_key(pr.id)
            )
            is_new = existing_record is None
            is_updated = False
            metadata_changed = False
            content_changed = False
            if existing_record:
                if existing_record.record_name != pr.title:
                    metadata_changed = True
                    is_updated = True
                content_changed = True
                is_updated = True

            label_names: list[str] = list(pr.labels)
            assignee_list: list[str] = [a.get("username") for a in pr.assignees]
            reviewer_names: list[str] = [r.get("username") for r in pr.reviewers]
            merged_by: str | None = pr.merged_by.get("username") if pr.merged_by else None
            external_group_id = f"{pr.project_id}-merge-requests"

            merge_request_record = PullRequestRecord(
                id=existing_record.id if existing_record else str(uuid.uuid4()),
                record_name=pr.title,
                external_record_id=merge_request_key(pr.id),
                record_type=RecordType.PULL_REQUEST.value,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                origin=OriginTypes.CONNECTOR.value,
                source_updated_at=parse_timestamp(pr.updated_at),
                source_created_at=parse_timestamp(pr.created_at),
                version=0,
                external_record_group_id=external_group_id,
                org_id=c.data_entities_processor.org_id,
                record_group_type=RecordGroupType.PROJECT.value,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=pr.web_url,
                status=pr.state,
                state_category=_MR_CATEGORY.get(pr.state),
                external_revision_id=str(parse_timestamp(pr.updated_at)),
                preview_renderable=False,
                mergeable=pr.merge_status,
                labels=label_names,
                inherit_permissions=True,
                assignee=assignee_list,
                merged_by=merged_by,
                review_name=reviewer_names,
                merged_at=datetime_to_epoch_ms(getattr(pr, "merged_at", None)),
                closed_at=datetime_to_epoch_ms(getattr(pr, "closed_at", None)),
                # As GitHub's PRs do: Jira keys and addresses in the title and description join the MR to
                # those records, in whichever connector holds them.
                related_external_records=mentions_in(pr.title or "", getattr(pr, "description", "") or ""),
            )
            return RecordUpdate(
                record=merge_request_record,
                is_new=is_new,
                is_updated=is_updated,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,
                permissions_changed=False,
                old_permissions=[],
                new_permissions=[],
                external_record_id=merge_request_key(pr.id),
            )
        except Exception as e:
            self.logger.error("Error processing merge request to pull request: %s", e, exc_info=True)
            raise

    # ------------------------------------------------------------------
    # Content streaming (block building)
    # ------------------------------------------------------------------

    async def build_pull_request_blocks(self, record: Record) -> bytes:
        """Build BlocksContainer JSON bytes for a merge-request record."""
        c = self.c
        raw_url = getattr(record, "weburl", "") or ""
        if not raw_url:
            raise HTTPException(
                HttpStatusCode.BAD_REQUEST.value,
                "Web URL is required for indexing merge request",
            )
        try:
            mr_number = parse_item_id_from_url(raw_url)
        except ValueError as e:
            raise HTTPException(HttpStatusCode.BAD_REQUEST.value, "Web URL is not a merge request URL") from e
        external_group_id = getattr(record, "external_record_group_id")
        if not external_group_id:
            raise HTTPException(HttpStatusCode.BAD_REQUEST.value, "Project id not found.")
        project_id = external_group_id.split("-")[0]

        mr_res = await c.runtime.ds_call(c.data_source.get_merge_request, project_id=project_id, mr_iid=mr_number)
        if not mr_res.success or not mr_res.data:
            raise_for_stream_fetch(
                success=mr_res.success,
                has_payload=bool(mr_res.data),
                connector=c.display_name,
                status=mr_res.status_code,
                message=mr_res.error,
            )

        base_project_url = f"{c._gitlab_base_url}/api/v4/projects/{project_id}"
        block_group_number = 0
        block_number = 0
        blocks: list[Block] = []
        block_groups: list[BlockGroup] = []
        list_remaining_attachments: list[RecordUpdate] = []
        mr = mr_res.data

        markdown_content_raw: str = getattr(mr, "description", "") or ""
        markdown_with_images_base64 = await c.attachments.embed_images_as_base64(markdown_content_raw, base_project_url)
        markdown_content_with_title = f"{mr.title}\n\n{markdown_with_images_base64}"
        list_child_records, remaining_attachments = await c.attachments.make_child_records_of_attachments(
            markdown_content_raw, record
        )
        list_remaining_attachments.extend(remaining_attachments)

        bg_0 = BlockGroup(
            index=block_group_number,
            name=record.record_name,
            type=GroupType.TEXT_SECTION.value,
            format=DataFormat.MARKDOWN.value,
            sub_type=GroupSubType.CONTENT.value,
            source_group_id=record.weburl,
            data=markdown_content_with_title,
            source_modified_date=string_to_datetime(mr.updated_at),
            requires_processing=True,
            children_records=list_child_records,
        )
        block_groups.append(bg_0)
        block_group_number += 1

        comments_bg, remaining_attachments = await c.comments.build_merge_request_comment_blocks(
            mr_url=record.weburl, parent_index=bg_0.index, record=record
        )
        block_groups.extend(comments_bg)
        block_group_number += len(comments_bg)
        list_remaining_attachments.extend(remaining_attachments)

        mr_commits_res = await c.runtime.ds_call(
            c.data_source.list_merge_requests_commits, project_id=project_id, mr_iid=mr_number,
        )
        if not mr_commits_res.success:
            raise_for_stream_fetch(
                success=mr_commits_res.success,
                has_payload=bool(mr_commits_res.data),
                connector=c.display_name,
                status=mr_commits_res.status_code,
                message=mr_commits_res.error,
            )

        # Already a plain list, read in the worker; never truth-test or iterate a lazy GitLab list here.
        commits_data = mr_commits_res.data or {}
        mr_commits = commits_data.get("commits") or []
        commits_block_start = block_number
        for commit in mr_commits:
            commit_web_url = getattr(commit, "web_url", "")
            commit_id = getattr(commit, "id", "")
            commit_committed_date = getattr(commit, "committed_date", "")
            block = Block(
                index=block_number,
                parent_index=block_group_number,
                type=BlockType.TEXT.value,
                sub_type=BlockSubType.COMMIT.value,
                weburl=commit_web_url,
                format=DataFormat.MARKDOWN,
                data=_cut_commit_message(redact_secrets(getattr(commit, "message", "") or "").text),
                source_id=commit_id,
                # GitLab's title is the whole first line of the message, uncut, so it is redacted and cut the same way.
                name=_cut_commit_message(redact_secrets(getattr(commit, "title", "") or "").text),
                source_creation_date=string_to_datetime(commit_committed_date),
            )
            block_number += 1
            blocks.append(block)

        if commits_data.get("more"):
            blocks.append(Block(
                index=block_number,
                parent_index=block_group_number,
                type=BlockType.TEXT.value,
                sub_type=BlockSubType.COMMIT.value,
                format=DataFormat.MARKDOWN,
                data=(f"This merge request has more than {len(mr_commits)} commits; "
                      f"the newest {len(mr_commits)} are indexed."),
                name="Commits not indexed",
            ))
            block_number += 1

        bg_new = BlockGroup(
            index=block_group_number,
            name="block group for commits",
            type=GroupType.COMMITS,
            description=f"List of commits for merge request : {mr_number}",
            children=BlockGroupChildren(
                block_ranges=[IndexRange(start=commits_block_start, end=block_number - 1)]
            ) if blocks else None,
        )
        block_groups.append(bg_new)
        wire_block_group_parent_children(block_groups)
        blocks_container = BlocksContainer(blocks=blocks, block_groups=block_groups)
        await c.issues.process_new_records(list_remaining_attachments)
        # Straight to UTF-8 bytes: model_dump_json's one str of the whole record takes 4 bytes per character as soon as
        # one emoji is in it, which doubled the peak memory of a large merge request.
        return blocks_container.__pydantic_serializer__.to_json(blocks_container, indent=2)

    # ------------------------------------------------------------------
    # Reindex helpers
    # ------------------------------------------------------------------

    def gitlab_project_id_and_iid_from_record(self, record: Record) -> tuple[str, int] | None:
        """Resolve GitLab project id and issue/MR IID from synced record fields."""
        external_group_id = getattr(record, "external_record_group_id", None) or ""
        if not external_group_id:
            return None
        project_part = external_group_id.split("-")[0]
        if not project_part:
            return None
        raw_url = getattr(record, "weburl", "") or ""
        if not raw_url:
            return None
        try:
            path = urlparse(raw_url).path
        except (TypeError, ValueError):
            return None
        segments = [s for s in path.split("/") if s]
        try:
            dash_idx = segments.index("-")
        except ValueError:
            return None
        if dash_idx + 2 >= len(segments):
            return None
        resource = segments[dash_idx + 1]
        if resource not in ("issues", "work_items", "merge_requests"):
            return None
        try:
            iid = int(segments[dash_idx + 2])
        except ValueError:
            return None
        return (project_part, iid)

    async def check_and_fetch_updated_record_for_reindex(
        self, record: Record
    ) -> tuple[Record, list[Any]] | None:
        """Fetch TICKET or PULL_REQUEST from GitLab; return updated data if source revision changed."""
        c = self.c
        # Only issues/MRs need a source refresh; CODE_FILE etc. re-queue as-is.
        if record.record_type not in (RecordType.TICKET, RecordType.PULL_REQUEST):
            return None

        parsed = self.gitlab_project_id_and_iid_from_record(record)
        if not parsed:
            self.logger.warning(
                "Cannot reindex-check GitLab %s %s: could not parse project/iid from weburl or external_record_group_id",
                record.record_type,
                record.id,
            )
            return None
        project_id, iid = parsed

        if record.record_type == RecordType.TICKET:
            issue_res = await c.runtime.ds_call(c.data_source.get_issue, project_id=project_id, issue_iid=iid)
            if not issue_res.success or not issue_res.data:
                self.logger.warning("Failed to fetch GitLab issue for reindex %s: %s", record.id, issue_res.error)
                return None
            issue = issue_res.data
            new_rev = str(parse_timestamp(issue.updated_at))
            prev_rev = getattr(record, "external_revision_id", None)
            if prev_rev and prev_rev == new_rev:
                return None
            ru = await c.issues._process_issue_incident_task_to_ticket(issue)
            if not ru:
                return None
            return (ru.record, ru.new_permissions)

        if record.record_type == RecordType.PULL_REQUEST:
            mr_res = await c.runtime.ds_call(c.data_source.get_merge_request, project_id=project_id, mr_iid=iid)
            if not mr_res.success or not mr_res.data:
                self.logger.warning("Failed to fetch GitLab merge request for reindex %s: %s", record.id, mr_res.error)
                return None
            mr = mr_res.data
            new_rev = str(parse_timestamp(mr.updated_at))
            prev_rev = getattr(record, "external_revision_id", None)
            if prev_rev and prev_rev == new_rev:
                return None
            ru = await self._process_mr_to_pull_request(mr)
            if not ru:
                return None
            return (ru.record, ru.new_permissions)

        return None

    # ------------------------------------------------------------------
    # Checkpoints
    # ------------------------------------------------------------------

    async def _get_mr_sync_checkpoint(self, project_id: int) -> int | None:
        """Return epoch-ms of last MR sync for a project."""
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.base.sync_point.sync_point import generate_record_sync_point_key
        try:
            key = generate_record_sync_point_key(
                Connectors.GITLAB.value, f"{project_id}-merge-requests", ""
            )
            data = await self.c.record_sync_point.read_sync_point(key)
            return data.get(GitlabLiterals.LAST_SYNC_TIME.value) if data else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Indexing flags
    # ------------------------------------------------------------------

    def _merge_requests_indexing_enabled(self) -> bool:
        c = self.c
        if not c.indexing_filters:
            return True
        from app.connectors.core.registry.filters import IndexingFilterKey
        return c.indexing_filters.is_enabled(IndexingFilterKey.MERGE_REQUESTS)

